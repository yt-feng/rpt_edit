#!/usr/bin/env python3
"""Push Portal translated Markdown reports into WeChat Official Account drafts.

The translated report workflow writes one folder per report under:

  portal_translated_reports/<date>/<report>/translated.md

This script converts those Markdown files into WeChat-compatible HTML, uploads
inline chart images through the article-image API, uploads one permanent image
material per article for the cover, creates draft items in chunks, and can
optionally submit those drafts for publishing.
"""
from __future__ import annotations

from portal_discovery_quality import report_source_metadata

import argparse
import hashlib
import html
import json
import mimetypes
import os
import re
import struct
import sys
import time
import unicodedata
import zlib
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import requests
from PIL import Image, ImageDraw

from wechat_account_routing import plan_destinations, wechat_publication_date
from wechat_accounts import ACCOUNT_NAMES, all_account_credentials
from wechat_draft_grouping import DEFAULT_ARTICLES_PER_DRAFT, account_group_sizes
from institution_names import ensure_title_has_institution, infer_institution_name
from wechat_title_optimizer import (
    clean_wechat_title as optimizer_clean_wechat_title,
    evidence_title_fallback,
    ensure_publishable_neutral_title,
    extract_wechat_keywords,
    title_quality_issues,
)
from wechat_jefferies import (SKIP_REASON as JEFFERIES_SKIP, draft_article_reason,
                             report_reason as jefferies_report_reason, skip_record as jefferies_skip_record)
from sensitive_content_guard import (
    hard_blocked_wechat_title_reason,
    neutralize_wechat_title,
    is_nomura_fixing_translation,
    nomura_sensitive_wechat_report_reason,
    nomura_sensitive_wechat_report_reasons,
    sanitize_wechat_stock_language,
)
from wechat_editorial_output import KC_REFERENCE, translated_wechat_markdown
from wechat_article_quality import (
    PORTAL_CTA_PATTERN,
    audit_wechat_article_markdown,
    contains_cta_sentence,
    contains_internal_wechat_title_text,
    sanitize_wechat_article_markdown,
    validate_wechat_reader_copy,
)
from wechat_image_quality import is_article_image_candidate, source_chart_images, is_publication_furniture_metadata
from free_editorial_images import download_editorial_image, attribution_html


BRAND = "外资精译"
AUTHOR = "KC桌面"
BOTTOM_DISCLAIMER = "——人工智能免责声明（部分内容由人工智能工具辅助生成）"
EDITOR_NAME = "KC"
LAYOUT_EDITOR_NAME = "胡桃"
TRANSLATION_VOLUNTEER_NAMES = (
    "Alex",
    "Daniel",
    "Emma",
    "Grace",
    "James",
    "Leo",
    "Mia",
    "Olivia",
    "Sophie",
)
PUBLIC_SITE_HOST = "".join(("kc", "desk", ".com"))
PUBLIC_SITE_HOST_PLACEHOLDER = "portal.example.invalid"
FINAL_CTA_TEXT = f"更新信息参见{PUBLIC_SITE_HOST_PLACEHOLDER}"
DEFAULT_BODY_HOOK = ""
DEFAULT_BODY_VISIBLE_CHARS = 1200
DEFAULT_MIN_INLINE_IMAGES = 3
DEFAULT_MAX_CONTENT_CHARS = 19500
DEFAULT_MAX_CONTENT_BYTES = 18000
RAW_MARKDOWN_TITLE_MAX_CHARS = 96
DISPLAY_TITLE_MAX_CHARS = 35
WECHAT_AUTHOR_MAX_BYTES = 20
WECHAT_TITLE_MIN_CHARS = 20
WECHAT_TITLE_MAX_CHARS = 35
CONTENT_HEADER_TITLE_MAX_CHARS = 35
WECHAT_DIGEST_SOFT_CHARS = 42
WECHAT_DIGEST_MAX_CHARS = 120
DEFAULT_WECHAT_IMAGE_UPLOAD_DELAY_SECONDS = 3.0
DEFAULT_WECHAT_ARTICLE_DELAY_SECONDS = 12.0
DEFAULT_WECHAT_DRAFT_DELAY_SECONDS = 90.0
DEFAULT_WECHAT_DRAFT_VERIFY_DELAY_SECONDS = 8.0
WECHAT_UPLOADIMG_MAX_BYTES = 1024 * 1024
WECHAT_UPLOADIMG_TARGET_BYTES = 930 * 1024
MID_IMAGE_PATH = "prompts/zsxq_mid.jpg"
DEFAULT_TRAILING_IMAGE = "prompts/zsxq_img.jpg"
# Shown at the very end of every article, after the 星球 QR image.
DEFAULT_AFTER_IMAGE_NOTE = FINAL_CTA_TEXT
POLLINATIONS_BASE_URL = "https://image.pollinations.ai/prompt/"
WECHAT_COVER_WIDTH = 1200
WECHAT_COVER_HEIGHT = 675
WECHAT_COVER_CROP_235_1 = "0_0.121693_1_0.878307"
WECHAT_COVER_CROP_1_1 = "0.21875_0_0.78125_1"
WECHAT_SAFE_COVER_WIDTH = 940
WECHAT_SAFE_COVER_HEIGHT = 400
WECHAT_SAFE_COVER_CROP_235_1 = "0_0_1_1"
WECHAT_SAFE_COVER_CROP_1_1 = "0.287234_0_0.712766_1"
WECHAT_REQUEST_MAX_ATTEMPTS = 5
WECHAT_REQUEST_RETRY_BASE_SECONDS = 1.5
WECHAT_REQUEST_RETRY_MAX_SECONDS = 20.0
WECHAT_RETRYABLE_STATUS_CODES = {408, 425, 429, 500, 502, 503, 504}
WECHAT_RETRYABLE_ERRCODES = {-1}
MID_ARTICLE_CTA_RE = re.compile(
    r"(扫码|社群|知识星球|星球|加微信|朋友圈|设为星标|设置星标|每日汇编|每天会把|"
    r"每天我会|国际信源汇编|完整报告与\s*(?:编辑|KC)评论|完整报告和\s*(?:编辑|KC)评论|更多国际信源|"
    r"喂给\s*AI|人工快速扫|市场\s*dynamics|图表合集|加入.*讨论|继续拆完整报告|"
    r"这篇可以沿着|几条线索看|重点不是复述报告|如果你是从|单篇文章只能解决|"
    rf"更新信息参见|{PORTAL_CTA_PATTERN}|k[cC]d[eE]sk(?:\.com)?)",
    re.I,
)
MID_ARTICLE_CTA_CONTEXT_RE = re.compile(
    r"(单篇(?:文章|报告)|每天|每日|汇编|完整报告|(?:编辑|KC)评论|图表合集|这篇).{0,30}"
    r"(AI|汇编|社群|扫码|星球|图表合集|市场主线|横向比较|继续追问|几条线索|变量如何互相验证)",
    re.I,
)
INSTITUTION_KEY_TO_CN = {
    "imf": "IMF",
    "bis": "国际清算银行",
    "worldbank": "世界银行",
    "world bank": "世界银行",
    "oecd": "经合组织",
    "adb": "亚洲开发银行",
    "wef": "世界经济论坛",
    "unctad": "联合国贸发会议",
    "wto": "世界贸易组织",
    "bruegel": "布鲁盖尔研究所",
    "wipo": "世界知识产权组织",
    "ecb": "欧洲央行",
    "rand": "兰德公司",
    "brookings": "布鲁金斯学会",
    "mckinsey": "麦肯锡",
    "bcg": "波士顿咨询",
    "bain": "贝恩",
    "ark": "木头姐ARK",
    "ark invest": "木头姐ARK",
}
DATE_DIR_RE = re.compile(r"^\d{6,8}$")
IMAGE_TOKEN_RE = re.compile(r"\[\[PORTAL_IMAGE_(\d{3})\]\]")
MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^\)]+)\)")
APPENDIX_RE = re.compile(
    r"^\s*#{1,6}\s*(?:附录|appendix|disclosure|disclaimer|important disclosures?|"
    r"analyst certification|重要披露|披露章节|披露|分析师认证|免责声明)\b",
    re.I,
)
TRAILING_DISCLOSURE_RE = re.compile(
    r"(?:仅供学习交流|不构成投资建议|deepseek|mineru|自动清洗|原报告作者|机构\s*logo|"
    r"For informational purposes only|Portions may be generated, translated, summarized, or edited with AI assistance|"
    r"translated by|generated by|"
    r"MS开展并寻求|MS\s+does and seeks|利益冲突|conflict of interest|"
    r"有关分析师认证|analyst certification|其他重要披露|important disclosures|"
    r"MS披露网站|MS Disclosure Website|投资代表|investment representative|"
    r"股价走势图|equity rating histories)",
    re.I,
)
USER_NOISE_LINE_RE = re.compile(
    r"^(?:MS亚洲有限公司\+?|MS ASIA LIMITED\+?|行业观点|Industry View|具吸引力|Attractive|"
    r"相关报告[:：].*|Related report:.*)$",
    re.I,
)
INSTITUTION_TITLE_ALIASES: list[tuple[str, list[str]]] = [
    ("高盛", ["GS", "Goldman Sachs"]),
    ("摩根大通", ["JPM", "J.P. Morgan", "JP Morgan", "JPMorgan"]),
    ("摩根士丹利", ["MS", "Morgan Stanley", "摩根斯坦利", "大摩"]),
    ("美银", ["BofA", "Bank of America", "美国银行", "美银证券"]),
    ("花旗", ["Citi", "Citigroup"]),
    ("瑞银", ["UBS"]),
    ("汇丰", ["HSBC"]),
    ("巴克莱", ["BARC", "Barclays"]),
    ("伯恩斯坦", ["Bernstein", "Sanford C. Bernstein", "Sanford Bernstein"]),
    ("杰富瑞", ["JEF", "Jefferies"]),
    ("德意志银行", ["DB", "Deutsche Bank", "德银"]),
    ("野村", ["NOM", "Nomura"]),
    ("美联储", ["Fed", "Federal Reserve"]),
]
TITLE_ALIAS_SEPARATOR_RE = r"(?:[：:，,、;；\-—]\s*)?"
INLINE_BROKER_ALIAS_PATTERN = (
    r"(?<![A-Za-z])(?:GS|JPM|JEF|NOM|BARC|DB|BofA|UBS|Citi|Citigroup|Goldman|"
    r"JPMorgan|Jefferies|Nomura|Barclays)(?![A-Za-z])"
)
INLINE_BROKER_ALIAS_RE = re.compile(INLINE_BROKER_ALIAS_PATTERN, re.I)


class WeChatError(RuntimeError):
    def __init__(self, message: str, errcode: int | None = None, errmsg: str = "") -> None:
        super().__init__(message)
        self.errcode = errcode
        self.errmsg = errmsg


def log(message: str) -> None:
    print(message, flush=True)


def pacing_sleep(label: str, seconds: float, dry_run: bool = False) -> None:
    if dry_run or seconds <= 0:
        return
    log(f"{label}: pacing sleep {seconds:.1f}s")
    time.sleep(seconds)


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def translation_volunteer_for_article(*identity_parts: Any) -> str:
    """Choose one stable approved English volunteer name for an article."""
    identity = "|".join(
        normalize_space(str(value)).casefold()
        for value in identity_parts
        if normalize_space(str(value))
    )
    if not identity:
        identity = "wechat-editorial-article"
    index = zlib.crc32(identity.encode("utf-8")) % len(TRANSLATION_VOLUNTEER_NAMES)
    return TRANSLATION_VOLUNTEER_NAMES[index]


def legacy_all_reports_skipped_by_translation_title_guard(summary: Any) -> bool:
    """Recognize pre-neutralization historical summaries during maintenance runs."""
    if not isinstance(summary, dict):
        return False
    selected_count = int(summary.get("selected_count") or 0)
    successful_count = int(summary.get("successful_count") or 0)
    sensitive_count = int(summary.get("sensitive_skipped_count") or 0)
    failures = summary.get("failures") or []
    return (
        selected_count > 0
        and successful_count == 0
        and sensitive_count >= selected_count
        and not failures
    )


def canonicalize_institution_title_name(title: str) -> str:
    normalized = normalize_space(title)
    normalized = normalized.replace("摩根斯坦利", "摩根士丹利")
    normalized = normalized.replace("美国银行", "美银")
    return normalized


def alias_pattern(alias: str) -> str:
    if alias.lower() == "bofa":
        return r"(?<![A-Za-z])BofA(?=(?:Q[1-4]|\d|[^A-Za-z]|$))"
    if re.fullmatch(r"[A-Z]{2,5}", alias):
        return rf"(?<![A-Za-z]){re.escape(alias)}(?![A-Za-z])"
    if re.fullmatch(r"[A-Za-z. ]+", alias):
        return r"\b" + re.escape(alias).replace(r"\ ", r"[\s._-]+") + r"\b"
    return re.escape(alias)


def limit_title_colons(title: str) -> str:
    cleaned = normalize_space(title).replace(":", "：")
    if "：" not in cleaned:
        return cleaned
    head, tail = cleaned.split("：", 1)
    tail = re.sub(r"\s*：\s*", "，", tail).strip(" ，")
    if not tail:
        return head.strip()
    return f"{head.strip()}：{tail}"


def clean_leading_report_slug(title: str) -> str:
    cleaned = normalize_space(title)
    cleaned = re.sub(
        r"^([^：:]{1,18}[：:]\s*)(?:\d{4}[-_])?\d{1,4}[-_]\d{1,4}[-_]+",
        r"\1",
        cleaned,
    )
    cleaned = re.sub(r"^(?:\d{4}[-_])?\d{1,4}[-_]\d{1,4}[-_]+", "", cleaned)

    def readable_slug_tail(value: str) -> str:
        if value.count("-") + value.count("_") < 3:
            return value
        chinese_chars = len(re.findall(r"[\u4e00-\u9fff]", value))
        latin_chars = len(re.findall(r"[A-Za-z]", value))
        if chinese_chars >= 6 and "_" not in value and latin_chars <= chinese_chars * 2:
            return value
        numeric_range_token = "␟"
        value = re.sub(r"(?<=\d)-(?=\d)", numeric_range_token, value)
        value = value.replace("_", " ")
        value = re.sub(r"\s*-{2,}\s*", "，", value)
        value = re.sub(r"\s*-\s*", " ", value)
        return normalize_space(value).replace(numeric_range_token, "-")

    for sep in ("：", ":"):
        if sep in cleaned:
            head, tail = cleaned.split(sep, 1)
            return f"{head.strip()}：{readable_slug_tail(tail.strip())}".strip("： ")
    return readable_slug_tail(cleaned).strip(" -_")


INSTITUTION_GENERIC_TITLE_PREFIX_RE = (
    r"(?:报告认为|报告指出|报告显示|报告称|报告|研报|研究|会议|观点|展望|"
    r"分析|简报|文章|数据显示|数据|指出|认为|称|表示)"
)
INSTITUTION_NAME_SUFFIX_RE = re.compile(r"(?:会议|报告|研究所|学会|公司|银行|咨询|组织|基金|论坛|委员会|集团|署|局|会)$")


def institution_title_stems(name: str) -> list[str]:
    base = canonicalize_institution_title_name(name).strip()
    if not base:
        return []
    candidates = [base]
    stem = INSTITUTION_NAME_SUFFIX_RE.sub("", base)
    if 2 <= len(stem) < len(base):
        candidates.append(stem)
    return sorted(dict.fromkeys(candidates), key=len, reverse=True)


def remove_redundant_institution_report_prefix(title: str) -> str:
    cleaned = normalize_space(title).replace(":", "：")
    if "：" not in cleaned:
        return cleaned
    head, tail = cleaned.split("：", 1)
    head = head.strip()
    tail = tail.strip()
    if not head or not tail:
        return cleaned
    for stem in institution_title_stems(head):
        escaped = re.escape(stem)
        patterns = [
            rf"^(?:{escaped})\s*(?:{INSTITUTION_GENERIC_TITLE_PREFIX_RE})\s*[：:，,、;；\-—]\s*",
            rf"^(?:{escaped})\s*[：:，,、;；\-—]\s*",
        ]
        for pattern in patterns:
            replaced = re.sub(pattern, "", tail, count=1, flags=re.I).strip(" ，,。；;：:、-—")
            if replaced != tail:
                tail = replaced
                break
    return f"{head}：{tail}" if tail else head


def remove_redundant_title_aliases(title: str) -> str:
    cleaned = clean_leading_report_slug(canonicalize_institution_title_name(title))
    cleaned = remove_redundant_institution_report_prefix(cleaned)
    for cn_name, aliases in INSTITUTION_TITLE_ALIASES:
        cleaned = re.sub(
            rf"^({re.escape(cn_name)})[：:]\s*{re.escape(cn_name)}\s*{TITLE_ALIAS_SEPARATOR_RE}",
            rf"\1：",
            cleaned,
            flags=re.I,
        )
        alias_group = "|".join(alias_pattern(alias) for alias in aliases)
        cleaned = re.sub(
            rf"^({re.escape(cn_name)})[：:]\s*(?:{alias_group})\s*{TITLE_ALIAS_SEPARATOR_RE}",
            rf"\1：",
            cleaned,
            flags=re.I,
        )
        cleaned = re.sub(
            rf"^(?:{alias_group})\s*[：:]\s*({re.escape(cn_name)})\s*{TITLE_ALIAS_SEPARATOR_RE}",
            rf"\1：",
            cleaned,
            flags=re.I,
        )
        cleaned = re.sub(
            rf"^({re.escape(cn_name)})\s*(?:\(|（)\s*(?:{alias_group})\s*(?:\)|）)\s*{TITLE_ALIAS_SEPARATOR_RE}",
            rf"\1：",
            cleaned,
            flags=re.I,
        )
    cleaned = remove_redundant_institution_report_prefix(cleaned)
    cleaned = remove_inline_broker_aliases(cleaned)
    cleaned = re.sub(r"\s*[：:]\s*", "：", cleaned)
    cleaned = re.sub(r"：{2,}", "：", cleaned)
    return limit_title_colons(cleaned).strip("：: -—")


def remove_inline_broker_aliases(title: str) -> str:
    cleaned = normalize_space(title)
    if not INLINE_BROKER_ALIAS_RE.search(cleaned):
        return cleaned
    action_words = r"(?:称|表示|认为|预计|拆解|发现|观察|调升|下调|重申|警告|指出|提到)"
    cleaned = re.sub(
        rf"{INLINE_BROKER_ALIAS_PATTERN}\s*(?={action_words})",
        "报告",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(
        rf"([：:，,、;；\-—])\s*{INLINE_BROKER_ALIAS_PATTERN}\s*([：:，,、;；\-—])?",
        r"\1",
        cleaned,
        flags=re.I,
    )
    cleaned = re.sub(INLINE_BROKER_ALIAS_PATTERN, "报告", cleaned, flags=re.I)
    cleaned = re.sub(r"报告报告", "报告", cleaned)
    cleaned = re.sub(r"[，,、]{2,}", "，", cleaned)
    cleaned = re.sub(r"：[,，、]+", "：", cleaned)
    return cleaned.strip(" ，,。；;：:、-—")


def strip_unexpected_leading_institution_prefix(title: str, institution_name: str) -> str:
    expected = canonicalize_institution_title_name(institution_name)
    cleaned = remove_redundant_title_aliases(title)
    for _ in range(3):
        for cn_name, aliases in INSTITUTION_TITLE_ALIASES:
            if canonicalize_institution_title_name(cn_name) == expected:
                continue
            prefix_group = "|".join([re.escape(cn_name), *(alias_pattern(alias) for alias in aliases)])
            replaced = re.sub(
                rf"^(?:{prefix_group})\s*[：:，,、;；\-—]\s*",
                "",
                cleaned,
                flags=re.I,
            ).strip()
            if replaced != cleaned:
                cleaned = replaced
                break
        else:
            break
    return cleaned


def draft_title_key(title: str) -> str:
    key = remove_redundant_title_aliases(title)
    key = re.sub(r"\s+", "", key)
    key = key.replace(":", "：")
    return key


def strip_title_institution_prefix(title: str) -> str:
    cleaned = remove_redundant_title_aliases(title)
    if "：" not in cleaned:
        return cleaned
    head, tail = cleaned.split("：", 1)
    if len(head) <= 12:
        return tail.strip(" ，,。；;：:")
    return cleaned


def title_fingerprint(title: str) -> str:
    cleaned = strip_markdown_markup(title)
    cleaned = remove_redundant_title_aliases(cleaned)
    cleaned = re.sub(r"^(?:标题|微信标题|公众号标题)\s*[：:]\s*", "", cleaned)
    cleaned = re.sub(r"[\s，,。；;：:、!！?？\-—“”\"'《》〈〉（）()【】\[\]]+", "", cleaned)
    return cleaned.lower()


def title_fingerprints(*titles: str) -> set[str]:
    keys: set[str] = set()
    for title in titles:
        for value in [title, strip_title_institution_prefix(title)]:
            key = title_fingerprint(value)
            if len(key) >= 8:
                keys.add(key)
    return keys


def text_is_duplicate_title(text: str, reference_titles: set[str]) -> bool:
    key = title_fingerprint(text)
    if len(key) < 8:
        return False
    for ref in reference_titles:
        overlap = min(len(key), len(ref))
        if overlap >= 10 and (key == ref or key in ref or ref in key):
            return True
    return False


def polish_title_focus(text: str) -> str:
    cleaned = normalize_space(text).strip(" ，,。；;：:、-—")
    cleaned = re.sub(r"矿业意外财", "矿业变量", cleaned)
    cleaned = re.sub(r"意外财", "变量", cleaned)
    cleaned = re.sub(r"财政可持续", "财政纪律", cleaned)
    cleaned = re.sub(r"安全改善", "安全形势", cleaned)
    cleaned = re.sub(r"宏观环境多元化", "多元化", cleaned)
    cleaned = re.sub(r"的前提条件$", "", cleaned)
    return cleaned.strip(" ，,。；;：:、-—")


def title_from_contrast(subject: str, focus: str) -> str:
    subject = normalize_space(subject).strip(" ，,。；;：:、-—")
    focus = polish_title_focus(focus)
    if not focus:
        return subject
    if subject and len(subject) <= 16:
        if subject.endswith(("修复", "改善", "回升", "调整", "变化")):
            return f"{subject}看{focus}"
        return f"{subject}要看{focus}"
    return f"{focus}更关键"


def repair_wechat_title_structure(title: str) -> str:
    cleaned = normalize_space(title).replace(":", "：").strip(" ，,。；;：:、-—")
    if not cleaned:
        return ""
    prefix = ""
    body = cleaned
    if "：" in cleaned:
        head, rest = cleaned.split("：", 1)
        if len(head) <= 14:
            prefix = f"{head.strip()}："
            body = rest.strip()

    body = re.sub(r"\s+", "", body)
    leading_focus = re.match(r"^(?:而是|但是|但)(?P<focus>[^，,。；;]{2,26})", body)
    if leading_focus:
        body = f"{polish_title_focus(leading_focus.group('focus'))}更关键"
    body = re.sub(r"不是优先选项", "优先级降低", body)
    body = re.sub(r"并非优先选项", "优先级降低", body)
    body = re.sub(r"^(?:而是|但是|但|其中|同时|并且|以及|所以|因为)", "", body)
    body = re.sub(r"^(?:真正)?(?:关键|重点)(?:不在|不是)[^，,。；;]{1,16}[，,]?(?:而是|是)", "", body)

    contrast = re.match(
        r"^(?P<subject>[^，,。；;]{0,18}?)[，,]?(?:缺的)?不是(?P<old>[^，,。；;]{1,18})[，,]?(?:而是|是)(?P<focus>[^，,。；;]{2,26})",
        body,
    )
    if contrast:
        body = title_from_contrast(contrast.group("subject"), contrast.group("focus"))
    else:
        leading_focus = re.match(r"^(?:而是)?(?P<focus>[^，,。；;]{2,22})[，,].*", body)
        if leading_focus and re.search(r"^(?:而是|不是)", body):
            body = f"{polish_title_focus(leading_focus.group('focus'))}更关键"

    body = polish_title_focus(body)
    body = re.sub(r"^(?:而是|但是|但|其中|同时|并且|以及|所以|因为)", "", body)
    body = re.sub(r"(?:而是|不是)$", "", body).strip(" ，,。；;：:、-—")
    return f"{prefix}{body}".strip("：: -—") if body else cleaned


def trim_title_complete(text: str, max_chars: int, min_chars: int = 0) -> str:
    cleaned = normalize_space(text).strip(" ，,。；;：:、-—")
    cleaned = repair_wechat_title_structure(cleaned)
    if len(cleaned) <= max_chars:
        return cleaned

    candidates: list[str] = []
    for match in re.finditer(r"[，,；;。！？!?]", cleaned):
        candidate = cleaned[: match.start()].strip(" ，,。；;：:、-—")
        if max(min_chars, 8) <= len(candidate) <= max_chars:
            candidates.append(candidate)
    if candidates:
        return candidates[-1]

    candidate = cleaned[:max_chars].strip(" ，,。；;：:、-—")
    next_char = cleaned[max_chars : max_chars + 1]
    if next_char and re.search(r"[A-Za-z]", next_char):
        candidate = re.sub(r"[A-Za-z]{1,8}$", "", candidate).strip(" ，,。；;：:、-—")
    candidate = re.sub(r"(?:以及|或者|因为|如果|但是|只是|而是|正在|成为|显示|指出|包括|对于|通过|需要|不是|还是|可以|已经|将|的|和|与|及|在|对|为|从|向|到|但|而)$", "", candidate)
    return candidate.strip(" ，,。；;：:、-—")


def trim_title_primary_clause(text: str, max_chars: int, min_chars: int = 0) -> str:
    cleaned = normalize_space(text).strip(" ，,。；;：:、-—")
    if len(cleaned) <= max_chars:
        return cleaned
    for match in re.finditer(r"[，,；;。！？!?]", cleaned):
        candidate = cleaned[: match.start()].strip(" ，,。；;：:、-—")
        if max(min_chars, 8) <= len(candidate) <= max_chars:
            return candidate
    return trim_title_complete(cleaned, max_chars, min_chars)


def remove_generic_title_noise(title: str) -> str:
    cleaned = normalize_space(title)
    candidate = re.sub(r"(?:[，,、]\s*)?公司情况更新(?:\s*[，,、])?", "，", cleaned)
    candidate = re.sub(r"\s*([：:，,、])\s*", r"\1", candidate)
    candidate = re.sub(r"[，,、]{2,}", "，", candidate)
    candidate = re.sub(r"：[,，、]+", "：", candidate).strip(" ，,、：:")
    if len(strip_title_institution_prefix(candidate)) >= 6:
        return candidate
    return cleaned


def fit_wechat_title(title: str, institution_name: str = "") -> str:
    cleaned = remove_redundant_title_aliases(title)
    cleaned = remove_generic_title_noise(cleaned)
    cleaned, _stock_changes = sanitize_wechat_stock_language(cleaned, strict_wording=False)
    cleaned = optimizer_clean_wechat_title(
        cleaned,
        institution_name,
        max_chars=max(RAW_MARKDOWN_TITLE_MAX_CHARS, WECHAT_TITLE_MAX_CHARS),
        strict_wording=False,
    )
    cleaned = remove_generic_title_noise(cleaned.replace("…", ""))
    cleaned = limit_title_colons(cleaned)
    cleaned = repair_wechat_title_structure(cleaned)
    if len(cleaned) <= WECHAT_TITLE_MAX_CHARS:
        return cleaned.strip("：: -—")

    prefix = ""
    tail = cleaned
    if "：" in cleaned:
        head, rest = cleaned.split("：", 1)
        if len(head) <= 12:
            prefix = f"{head}："
            tail = rest

    if prefix and len(prefix) < WECHAT_TITLE_MAX_CHARS - 8:
        tail_budget = WECHAT_TITLE_MAX_CHARS - len(prefix)
        fitted_tail = trim_title_primary_clause(tail, tail_budget, max(8, WECHAT_TITLE_MIN_CHARS - len(prefix)))
        if fitted_tail:
            return f"{prefix}{fitted_tail}".strip("：: -—")
    return trim_title_primary_clause(cleaned, WECHAT_TITLE_MAX_CHARS, WECHAT_TITLE_MIN_CHARS).strip("：: -—")


def content_header_title(raw_title: str, wechat_title: str) -> str:
    raw_clean = remove_redundant_title_aliases(raw_title).replace("…", "")
    raw_clean = repair_wechat_title_structure(raw_clean)
    body = strip_title_institution_prefix(raw_clean)
    outer_body = strip_title_institution_prefix(wechat_title)
    refs = title_fingerprints(wechat_title, outer_body)

    clauses = [
        item.strip(" ，,。；;：:、-—")
        for item in re.split(r"[，,；;。！？!?]+", body)
        if item.strip(" ，,。；;：:、-—")
    ]
    if len(clauses) >= 2:
        for start in range(1, len(clauses)):
            candidate = "，".join(clauses[start:])
            if 10 <= len(candidate) <= CONTENT_HEADER_TITLE_MAX_CHARS and not text_is_duplicate_title(candidate, refs):
                return candidate
            fitted = trim_title_complete(candidate, CONTENT_HEADER_TITLE_MAX_CHARS, 10)
            if 10 <= len(fitted) <= CONTENT_HEADER_TITLE_MAX_CHARS and not text_is_duplicate_title(fitted, refs):
                return fitted

    fitted_body = trim_title_complete(body, CONTENT_HEADER_TITLE_MAX_CHARS, 10)
    if fitted_body and not text_is_duplicate_title(fitted_body, refs):
        return fitted_body
    return trim_title_complete(strip_title_institution_prefix(wechat_title), CONTENT_HEADER_TITLE_MAX_CHARS, 8) or wechat_title


def sharpen_wechat_title(title: str, institution_name: str = "") -> str:
    cleaned = remove_redundant_title_aliases(strip_markdown_markup(title))
    cleaned = re.sub(r"^(?:标题|微信标题)\s*[：:]\s*", "", cleaned)
    cleaned = re.sub(r"真正的变量不是", "关键不是", cleaned)
    cleaned = re.sub(r"而是企业能否", "而是能否", cleaned)
    cleaned = re.sub(r"正在经历的不是", "不是", cleaned)
    cleaned = re.sub(r"真正的分水岭", "分水岭", cleaned)
    if institution_name:
        cleaned = strip_unexpected_leading_institution_prefix(cleaned, institution_name)
        cleaned = ensure_title_has_institution(cleaned, canonicalize_institution_title_name(institution_name))
    return fit_wechat_title(cleaned, institution_name)


def truncate_chars(text: str, max_chars: int) -> str:
    text = normalize_space(text)
    if len(text) <= max_chars:
        return text
    return trim_title_complete(text, max_chars, min(18, max(8, max_chars // 2)))


def truncate_utf8_bytes(text: str, max_bytes: int, suffix: str = "…") -> str:
    text = normalize_space(text)
    if len(text.encode("utf-8")) <= max_bytes:
        return text

    suffix_bytes = suffix.encode("utf-8")
    budget = max_bytes - len(suffix_bytes)
    if budget <= 0:
        return text.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")

    kept: list[str] = []
    used = 0
    for char in text:
        size = len(char.encode("utf-8"))
        if used + size > budget:
            break
        kept.append(char)
        used += size
    return "".join(kept).rstrip() + suffix


def visible_char_count(text: str) -> int:
    return len(re.sub(r"\s+", "", strip_markdown_markup(text or "")))


def utf8_byte_count(text: str) -> int:
    return len((text or "").encode("utf-8"))


def truncate_visible_text(text: str, max_chars: int, suffix: str = "…") -> str:
    text = normalize_space(strip_markdown_markup(text))
    if max_chars <= 0 or visible_char_count(text) <= max_chars:
        return text
    budget = max(1, max_chars - visible_char_count(suffix))
    kept: list[str] = []
    used = 0
    for char in text:
        if char.isspace():
            kept.append(char)
            continue
        if used >= budget:
            break
        kept.append(char)
        used += 1
    candidate = normalize_space("".join(kept)).rstrip("，,。；;：:")
    for pattern in [r"[。！？!?；;]", r"[，,]"]:
        positions = [match.end() for match in re.finditer(pattern, candidate)]
        positions = [pos for pos in positions if pos >= min(36, max(18, budget // 2))]
        if positions:
            return candidate[: positions[-1]].strip()
    candidate = re.sub(r"(?:以及|或者|因为|如果|但是|只是|而是|正在|成为|显示|指出|包括|对于|通过|需要|不是|还是|可以|已经|将|的|和|与|及|在|对|为|从|向|到|但|而)$", "", candidate)
    return candidate.strip("，,。；;：:") + ("。" if candidate else "")


def truncate_complete_sentences(text: str, max_chars: int) -> str:
    """Fit prose without manufacturing a sentence ending after a hard cut."""
    normalized = normalize_space(strip_markdown_markup(text))
    if max_chars <= 0:
        return ""
    if visible_char_count(normalized) <= max_chars:
        return normalized

    candidates: list[str] = []
    for match in re.finditer(r"[。！？!?]", normalized):
        candidate = normalized[: match.end()].strip()
        if visible_char_count(candidate) <= max_chars:
            candidates.append(candidate)
        else:
            break
    return candidates[-1] if candidates else ""


def latest_date_dir(root: Path) -> Path:
    if not root.exists():
        raise RuntimeError(f"Translated root not found: {root}")
    candidates = [p for p in root.iterdir() if p.is_dir() and DATE_DIR_RE.match(p.name)]
    if not candidates:
        raise RuntimeError(f"No date-named folders found under {root}")
    return max(candidates, key=lambda p: int(p.name))


def parse_selection_limit(value: str, label: str) -> int | None:
    normalized = str(value or "").strip().lower()
    if normalized in {"all", "*"}:
        return None
    try:
        limit = int(normalized)
    except ValueError as exc:
        raise ValueError(f"{label} must be a positive integer or 'all'") from exc
    if limit < 1:
        raise ValueError(f"{label} must be at least 1, or use 'all'")
    return limit


def parse_institution_filter(value: str) -> set[str]:
    filters: set[str] = set()
    for raw in (value or "").split(","):
        token = normalize_space(raw)
        if not token or token.lower() in {"all", "*"}:
            continue
        filters.add(INSTITUTION_KEY_TO_CN.get(token.lower(), token))
    return filters


def find_report_dirs(date_dir: Path) -> list[Path]:
    return sorted(
        [p for p in date_dir.iterdir() if p.is_dir() and (p / "translated.md").exists()],
        key=lambda p: p.name,
    )


def read_json(path: Path) -> dict[str, Any] | list[Any] | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return None


def clean_source_report_name(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    name = Path(raw).name
    name = re.sub(r"\.pdf$", "", name, flags=re.I)
    name = re.sub(r"^\d{4}-", "", name)
    name, _stock_changes = sanitize_wechat_stock_language(name)
    name = re.sub(r"\s+", " ", name.replace("_", " ")).strip(" -._")
    return name[:240]


def source_report_name_from_xhs_dir(report_dir: Path) -> str:
    status = read_json(report_dir / "status.json")
    if isinstance(status, dict):
        cleaned = clean_source_report_name(status.get("source_pdf"))
        if cleaned:
            return cleaned
    return clean_source_report_name(report_dir.name)


def source_report_name_from_translated_dir(report_dir: Path, status: dict[str, Any] | list[Any] | None) -> str:
    if isinstance(status, dict):
        for key in ["source_report_original_name", "source_pdf", "original_report_name"]:
            cleaned = clean_source_report_name(status.get(key))
            if cleaned:
                return cleaned
        source_report_dir = status.get("source_report_dir")
        if source_report_dir:
            cleaned = source_report_name_from_xhs_dir(Path(str(source_report_dir)))
            if cleaned:
                return cleaned
    return clean_source_report_name(report_dir.name)


def strip_markdown_markup(text: str) -> str:
    text = re.sub(r"^\s*#{1,6}\s*", "", text)
    text = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    text = MD_IMAGE_RE.sub("", text)
    text = IMAGE_TOKEN_RE.sub("", text)
    return normalize_space(text)


def title_from_markdown(markdown: str, fallback: str) -> str:
    headings: list[str] = []
    for raw in markdown.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            title = strip_markdown_markup(line)
            if title and not APPENDIX_RE.match(line):
                headings.append(title)
        if len(headings) >= 2:
            break
    if not headings:
        return truncate_chars(fallback, RAW_MARKDOWN_TITLE_MAX_CHARS)
    if len(headings) == 1:
        return truncate_chars(headings[0], RAW_MARKDOWN_TITLE_MAX_CHARS)
    combined = f"{headings[0]}：{headings[1]}"
    return truncate_chars(combined, RAW_MARKDOWN_TITLE_MAX_CHARS)


def replace_first_markdown_heading(markdown: str, title: str) -> str:
    """Keep the visible in-article heading aligned with the public title."""
    lines = (markdown or "").splitlines()
    for index, raw in enumerate(lines):
        if re.match(r"^\s*#{1,6}\s+", raw):
            lines[index] = f"# {title}"
            return "\n".join(lines).strip() + "\n"
    return f"# {title}\n\n{(markdown or '').strip()}\n"


def neutralize_markdown_headings(markdown: str, title: str) -> tuple[str, list[str]]:
    """Neutralize every visible Markdown heading while retaining all sections."""
    lines = replace_first_markdown_heading(markdown, title).splitlines()
    changes: list[str] = []
    first_heading_seen = False
    for index, raw in enumerate(lines):
        match = re.match(r"^(\s*#{1,6})\s+(.+?)\s*$", raw)
        if not match:
            continue
        if not first_heading_seen:
            first_heading_seen = True
            continue
        heading_title = match.group(2).strip()
        neutral_heading, heading_changes = neutralize_wechat_title(heading_title)
        if heading_changes:
            lines[index] = f"{match.group(1)} {neutral_heading}"
            changes.append(f"{heading_title}->{neutral_heading}")
    return "\n".join(lines).strip() + "\n", changes


def clean_digest_candidate(text: str) -> str:
    cleaned = strip_markdown_markup(text)
    cleaned = cleaned.replace(BRAND, "")
    cleaned = re.sub(r"^Portal Suite(?:[—-]+外资精译)?", "", cleaned)
    cleaned = re.sub(r"^原创\s*[：:]?\s*[A-Za-z0-9_\-]+", "", cleaned, flags=re.I)
    cleaned = re.sub(r"^(?:摘要|简介|导读)\s*[：:]\s*", "", cleaned)
    cleaned = remove_redundant_title_aliases(cleaned)
    cleaned = strip_title_institution_prefix(cleaned)
    cleaned = remove_generic_title_noise(cleaned)
    cleaned = TRAILING_DISCLOSURE_RE.sub("", cleaned)
    cleaned = normalize_space(cleaned).strip(" ，,。；;：:、-—")
    if not cleaned or is_mid_article_cta_text(cleaned):
        return ""
    if re.match(r"^(?:图|表)\s*\d+[\.:：\s]", cleaned) or cleaned.startswith("来源："):
        return ""
    return cleaned


def fit_digest_text(text: str) -> str:
    cleaned = clean_digest_candidate(text)
    if not cleaned:
        return ""
    cleaned = repair_digest_structure(cleaned)
    delimiter_matches = list(re.finditer(r"[，,；;。！？!?]", cleaned))
    if delimiter_matches:
        tail = cleaned[delimiter_matches[-1].end() :].strip(" ，,。；;：:、-—")
        tail_has_predicate = bool(re.search(r"(是|为|在|有|成|变|增|降|缩|涨|跌|创|破|回|需|将|会|已|能|吃掉|分水岭|缩水)", tail))
        if tail and (len(tail) <= 4 or (len(tail) <= 7 and not tail_has_predicate)):
            cleaned = cleaned[: delimiter_matches[-1].start()].strip(" ，,。；;：:、-—")
    if len(cleaned) <= WECHAT_DIGEST_SOFT_CHARS:
        return complete_digest_sentence(cleaned)

    soft_candidates: list[str] = []
    soft_limit = min(WECHAT_DIGEST_SOFT_CHARS, WECHAT_DIGEST_MAX_CHARS)
    for match in re.finditer(r"[，,；;。！？!?]", cleaned):
        candidate = cleaned[: match.start()].strip(" ，,。；;：:、-—")
        if 18 <= len(candidate) <= soft_limit:
            soft_candidates.append(candidate)
    if soft_candidates:
        return complete_digest_sentence(soft_candidates[-1])

    if len(cleaned) <= WECHAT_DIGEST_MAX_CHARS:
        return complete_digest_sentence(cleaned)
    return complete_digest_sentence(trim_title_complete(cleaned, WECHAT_DIGEST_MAX_CHARS - 1, 18))


def repair_digest_structure(text: str) -> str:
    cleaned = normalize_space(text).strip(" ，,。；;：:、-—")
    if not cleaned:
        return ""
    if re.search(r"(?:不是|而是|并非优先选项|不是优先选项)", cleaned) or re.match(
        r"^(?:而是|但是|但|其中|同时|并且|以及|所以|因为)",
        cleaned,
    ):
        cleaned = strip_title_institution_prefix(repair_wechat_title_structure(cleaned))
    cleaned = re.sub(r"不是优先选项", "优先级降低", cleaned)
    cleaned = re.sub(r"并非优先选项", "优先级降低", cleaned)
    cleaned = re.sub(r"^(.{2,28})要看(.{2,40})$", r"\1的观察重点是\2", cleaned)
    cleaned = re.sub(r"观察重点是观察重点是", "观察重点是", cleaned)
    cleaned = re.sub(r"[，,、]{2,}", "，", cleaned)
    cleaned = dedupe_digest_clauses(cleaned)
    return cleaned.strip(" ，,。；;：:、-—")


def dedupe_digest_clauses(text: str) -> str:
    clauses = [
        item.strip(" ，,。；;：:、-—")
        for item in re.split(r"[，,；;。！？!?]+", normalize_space(text))
        if item.strip(" ，,。；;：:、-—")
    ]
    if len(clauses) <= 1:
        return normalize_space(text)
    kept: list[str] = []
    keys: list[str] = []
    for clause in clauses:
        key = title_fingerprint(clause)
        if key and any(len(key) >= 6 and (key in old or old in key) for old in keys):
            continue
        kept.append(clause)
        if key:
            keys.append(key)
    return "，".join(kept)


def complete_digest_sentence(text: str) -> str:
    cleaned = normalize_space(text).strip(" ，,。；;：:、-—")
    if not cleaned:
        return ""
    if len(cleaned) >= WECHAT_DIGEST_MAX_CHARS:
        cleaned = trim_title_complete(cleaned, WECHAT_DIGEST_MAX_CHARS - 1, 18)
    if cleaned and cleaned[-1] not in "。！？!?":
        cleaned += "。"
    return cleaned


def digest_from_article_text(
    markdown: str,
    raw_title: str,
    wechat_title: str,
    header_title: str,
) -> str:
    candidates = [
        raw_title,
        f"{strip_title_institution_prefix(wechat_title)}，{header_title}" if header_title else "",
        wechat_title,
        header_title,
    ]
    for raw in clean_markdown(markdown).splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith(">"):
            continue
        if IMAGE_TOKEN_RE.fullmatch(line) or MD_IMAGE_RE.fullmatch(line):
            continue
        candidates.append(line)

    seen: set[str] = set()
    for candidate in candidates:
        digest = fit_digest_text(candidate)
        key = title_fingerprint(digest)
        if digest and key not in seen and len(digest) >= 12:
            return digest
        if key:
            seen.add(key)
    return fit_digest_text(wechat_title or header_title or raw_title)


def digest_from_markdown(markdown: str) -> str:
    raw_title = title_from_markdown(markdown, "")
    header_title = strip_title_institution_prefix(raw_title)
    return digest_from_article_text(markdown, raw_title, raw_title, header_title)


def clean_markdown(markdown: str) -> str:
    markdown = strip_managed_image_annotations(markdown)
    cleaned: list[str] = []
    in_code = False
    for raw in markdown.splitlines():
        line = raw.rstrip()
        if managed_image_annotation_kind(line):
            continue
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            continue
        if APPENDIX_RE.match(line):
            break
        if USER_NOISE_LINE_RE.match(normalize_space(line)):
            continue
        if TRAILING_DISCLOSURE_RE.search(line):
            break
        cleaned.append(line)
    text, _stock_changes = sanitize_wechat_stock_language(
        "\n".join(cleaned).strip(),
        strict_h1_wording=False,
    )
    text, _editorial_changes = sanitize_wechat_article_markdown(text)
    return text


def is_mid_article_cta_text(text: str) -> bool:
    cleaned = "\n".join(strip_markdown_markup(line) for line in (text or "").splitlines())
    if not cleaned:
        return False
    return contains_cta_sentence(cleaned, MID_ARTICLE_CTA_RE, MID_ARTICLE_CTA_CONTEXT_RE)


def strip_mid_article_cta_sentences(text: str) -> str:
    cleaned = normalize_space(text)
    if not is_mid_article_cta_text(cleaned):
        return cleaned
    sentences = re.findall(r"[^。！？!?；;]+[。！？!?；;]?", cleaned)
    kept = [
        sentence.strip()
        for sentence in sentences
        if sentence.strip() and not is_mid_article_cta_text(sentence)
    ]
    return normalize_space("".join(kept))


def highlight_terms_pattern(terms: list[str]) -> re.Pattern[str]:
    parts: list[str] = []
    for term in sorted(terms, key=len, reverse=True):
        escaped = re.escape(term).replace(r"\ ", r"\s+")
        if re.fullmatch(r"[A-Za-z0-9. &+-]+", term):
            parts.append(rf"(?<![A-Za-z]){escaped}(?![A-Za-z])")
        else:
            parts.append(escaped)
    return re.compile("|".join(parts), re.I)


HIGHLIGHT_BIG_NAME_RE = highlight_terms_pattern(
    [
        "Goldman Sachs",
        "Morgan Stanley",
        "J.P. Morgan",
        "JP Morgan",
        "JPMorgan",
        "Federal Reserve",
        "Bernstein",
        "高盛",
        "摩根大通",
        "摩根士丹利",
        "摩根斯坦利",
        "美联储",
        "伯恩斯坦",
        "美银",
        "花旗",
        "瑞银",
        "汇丰",
        "巴克莱",
        "德意志银行",
        "德银",
        "野村",
        "洪灏",
        "邢自强",
        "辜朝明",
        "特朗普",
        "马斯克",
        "Goldman",
        "JPM",
        "BofA",
        "Citi",
        "UBS",
        "HSBC",
        "Fed",
        "Trump",
        "Musk",
    ]
)
HIGHLIGHT_UPSIDE_RE = highlight_terms_pattern(
    [
        "强于预期",
        "高于预期",
        "超预期",
        "触底回升",
        "预期差",
        "上修",
        "改善",
        "回升",
        "复苏",
        "加速",
        "韧性",
        "拐点",
        "催化",
        "扩张",
        "降息",
        "宽松",
    ]
)
HIGHLIGHT_RISK_RE = highlight_terms_pattern(
    [
        "低于预期",
        "不及预期",
        "下行风险",
        "下修",
        "放缓",
        "承压",
        "压力",
        "风险",
        "疲软",
        "收缩",
        "亏损",
        "违约",
        "衰退",
        "通缩",
    ]
)
HIGHLIGHT_INSIGHT_RE = highlight_terms_pattern(
    [
        "KC评论",
        "编辑评论",
        "换句话说",
        "这意味着",
        "核心是",
        "关键是",
        "重点是",
        "更重要的是",
        "注意",
        "一句话",
    ]
)
HIGHLIGHT_METRIC_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:\d+(?:\.\d+)?\s*(?:%|pct|bp|bps|万亿|亿元|亿美元|亿|万|倍|x|X)|"
    r"20\d{2}年?|Q[1-4]|FY\d{2,4}|[一二三四五六七八九十]+季度)(?![A-Za-z0-9])",
    re.I,
)
HIGHLIGHT_RULES: list[tuple[str, re.Pattern[str], str]] = [
    ("insight", HIGHLIGHT_INSIGHT_RE, "color:#2F8F5B;font-weight:700;text-decoration:underline;"),
    ("big_name", HIGHLIGHT_BIG_NAME_RE, "color:#2457A7;font-weight:700;"),
    ("upside", HIGHLIGHT_UPSIDE_RE, "color:#2F8F5B;font-weight:700;"),
    ("risk", HIGHLIGHT_RISK_RE, "color:#B26B00;font-weight:700;text-decoration:underline;"),
    ("metric", HIGHLIGHT_METRIC_RE, "color:#2457A7;font-weight:700;text-decoration:underline;"),
]


def highlight_text_segment(segment: str, max_highlights: int) -> str:
    output: list[str] = []
    pos = 0
    count = 0
    while pos < len(segment):
        best: tuple[int, int, str, re.Match[str]] | None = None
        for _kind, pattern, style in HIGHLIGHT_RULES:
            match = pattern.search(segment, pos)
            if not match:
                continue
            candidate = (match.start(), -(match.end() - match.start()), style, match)
            if best is None or candidate[:2] < best[:2]:
                best = candidate
        if best is None or count >= max_highlights:
            output.append(segment[pos:])
            break
        _start, _length_key, style, match = best
        if match.start() > pos:
            output.append(segment[pos : match.start()])
        matched_text = match.group(0)
        output.append(f'<span style="{style}">{matched_text}</span>')
        pos = match.end()
        count += 1
    return "".join(output)


def apply_wechat_highlights(content: str, context: str = "body") -> str:
    if not content:
        return content
    max_highlights = 5 if context == "comment" else 7
    pieces = re.split(r"(<[^>]+>)", content)
    highlighted: list[str] = []
    in_code = False
    for piece in pieces:
        if not piece:
            continue
        if piece.startswith("<") and piece.endswith(">"):
            tag = piece.lower()
            if tag.startswith("<code"):
                in_code = True
            elif tag.startswith("</code"):
                in_code = False
            highlighted.append(piece)
            continue
        highlighted.append(piece if in_code else highlight_text_segment(piece, max_highlights))
    return "".join(highlighted)


def inline_markdown(text: str, context: str = "body") -> str:
    escaped = html.escape(text, quote=False)
    escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
    return apply_wechat_highlights(escaped, context)


def paragraph_html(text: str) -> str:
    content = inline_markdown(normalize_space(text))
    if not content:
        return ""
    if re.match(r"^(?:图|表)\s*\d+[\.:：\s]", content):
        return f'<p style="margin:18px 0 8px;color:#3f4a5a;font-weight:600;">{content}</p>'
    if content.startswith("来源：") or content.lower().startswith("source:"):
        return f'<p style="margin:4px 0 16px;color:#7a8494;font-size:13px;">{content}</p>'
    return f'<p style="margin:10px 0;line-height:1.78;color:#202631;font-size:16px;">{content}</p>'


def portal_comment_html(text: str) -> str:
    normalized = normalize_space(text)
    normalized = re.sub(
        r"^(?:(?:\*\*|__)?\s*)?(?:编辑评论|KC评论)\s*[：:]\s*(?:(?:\*\*|__)?\s*)?",
        "",
        normalized,
        flags=re.I,
    )
    citation = KC_REFERENCE.search(normalized)
    content = inline_markdown(normalized[:citation.start()] if citation else normalized, context="comment")
    if citation:
        from kc_web_evidence import source_url
        url = source_url(citation[2])
        if url:
            label = html.escape(citation[1])
            content += f'（外部参照：<a href="{html.escape(url, quote=True)}">{label}</a>）'
    if not content:
        return ""
    return (
        '<section style="margin:18px 0;padding:13px 15px;background:#F1F8F4;'
        'border-left:4px solid #2F8F5B;color:#223044;font-size:15px;line-height:1.75;">'
        f"<strong>KC评论：</strong> {content}"
        "</section>"
    )


def is_explicit_portal_comment(text: str) -> bool:
    return bool(re.match(
        r"^(?:(?:\*\*|__)?\s*)?(?:编辑评论|KC评论)\s*[：:]",
        normalize_space(text),
        flags=re.I,
    ))


def blockquote_html(text: str) -> str:
    content = inline_markdown(normalize_space(text))
    if not content:
        return ""
    return (
        '<blockquote style="margin:16px 0;padding:10px 14px;border-left:3px solid #AAB4C3;'
        'background:#F7F8FA;color:#4B5565;font-size:15px;line-height:1.75;">'
        f"{content}"
        "</blockquote>"
    )


def is_figure_meta_line(text: str) -> bool:
    content = normalize_space(strip_markdown_markup(text))
    return bool(re.match(r"^(?:图|表)\s*\d+[\.:：\s]", content)) or content.startswith("来源：") or content.lower().startswith("source:")


def heading_html(level: int, text: str) -> str:
    content = inline_markdown(strip_markdown_markup(text))
    if not content:
        return ""
    if level <= 1:
        return f'<h2 style="margin:24px 0 12px;color:#152033;font-size:22px;line-height:1.35;">{content}</h2>'
    return f'<h3 style="margin:22px 0 10px;color:#1f2f46;font-size:18px;line-height:1.4;">{content}</h3>'


def image_html(url: str, alt: str = "chart") -> str:
    if contains_internal_wechat_title_text(alt):
        alt = "报告图表"
    safe_url = html.escape(url, quote=True)
    safe_alt = html.escape(alt or "chart", quote=True)
    return (
        '<p style="margin:14px 0;text-align:center;">'
        f'<img src="{safe_url}" alt="{safe_alt}" style="max-width:100%;height:auto;display:block;margin:0 auto;" />'
        "</p>"
    )


def brand_header_html(brand: str, title: str) -> str:
    return (
        '<section style="margin:0 0 22px;padding:18px 16px;border-left:5px solid #C9A227;'
        'background:#F7F3E8;">'
        f'<p style="margin:0 0 8px;color:#7A5B12;font-size:14px;font-weight:700;">{html.escape(brand)}</p>'
        f'<p style="margin:0;color:#142033;font-size:21px;font-weight:700;line-height:1.4;">{html.escape(title)}</p>'
        "</section>"
    )


def footer_html(disclaimer: str, translator_name: str = "") -> str:
    disclosure = normalize_space(disclaimer) or BOTTOM_DISCLAIMER
    volunteer = normalize_space(translator_name) or TRANSLATION_VOLUNTEER_NAMES[0]
    return (
        '<section style="margin:28px 0 0;padding-top:12px;border-top:1px solid #D9DEE7;'
        'color:#737D8C;font-size:12px;line-height:1.75;">'
        f'<p style="margin:0 0 8px;">{html.escape(disclosure)}</p>'
        '<p style="margin:0;">'
        f"撰稿：{html.escape(volunteer)}<br />"
        f"责编：{html.escape(EDITOR_NAME)}<br />"
        f"排版：{html.escape(LAYOUT_EDITOR_NAME)}"
        "</p>"
        "</section>"
    )


def source_report_footer_html(source_report_name: str) -> str:
    source_report_name, _stock_changes = sanitize_wechat_stock_language(source_report_name)
    source_report_name = normalize_space(source_report_name).strip(" -_.,，;；:：")
    if not source_report_name:
        return ""
    return (
        '<p style="margin:16px 0 0;color:#A3ABB8;font-size:12px;line-height:1.55;'
        'text-align:left;">'
        f"Original report: {html.escape(source_report_name)}"
        "</p>"
    )


def hook_html(text: str) -> str:
    if not text:
        return ""
    return (
        '<p style="margin:24px 0 12px;padding:14px 16px;background:#F7F3E8;'
        'border-left:4px solid #C9A227;color:#152033;font-size:16px;line-height:1.75;font-weight:600;">'
        f"{html.escape(text)}"
        "</p>"
    )


def keyword_bridge_html(keywords: list[str]) -> str:
    return ""


def referenced_markdown_image_keys(markdown: str) -> set[str]:
    keys: set[str] = set()
    for match in IMAGE_TOKEN_RE.finditer(markdown or ""):
        keys.add(f"[[PORTAL_IMAGE_{match.group(1)}]]")
    for match in MD_IMAGE_RE.finditer(markdown or ""):
        ref = match.group(2).strip()
        if ref:
            keys.add(ref)
            keys.add(Path(ref).name)
    return keys


def after_image_note_html(text: str) -> str:
    """Follow-and-star reminder shown at the very end, after the 星球 QR image."""
    if not text:
        return ""
    return (
        '<p style="margin:16px 0 0;padding:14px 16px;background:#EAF2FB;'
        'border-left:4px solid #2E6FB7;color:#152033;font-size:15px;line-height:1.75;font-weight:600;">'
        f"{html.escape(text)}"
        "</p>"
    )


def compose_limited_html(parts: list[str], tail_parts: list[str], max_chars: int, required=()) -> str:
    tail = [part for part in tail_parts if part]
    if max_chars <= 0:
        return "\n".join(part for part in [*parts, *tail] if part)
    full = "\n".join(part for part in [*parts, *tail] if part)
    if len(full) <= max_chars:
        return full

    limited: list[str] = []
    if required:
        # Preserve complete commentary and its source even under the raw HTML limit.
        reserved = set(required)
        remaining = max_chars - sum(len(part) + 1 for part in [*required, *tail])
        for part in parts:
            if part in reserved:
                limited.append(part)
            elif len(part) + 1 <= remaining:
                limited.append(part)
                remaining -= len(part) + 1
        return "\n".join([*limited, *tail])
    for part in parts:
        candidate = "\n".join(item for item in [*limited, part, *tail] if item)
        if len(candidate) > max_chars:
            break
        limited.append(part)
    return "\n".join(part for part in [*limited, *tail] if part)


def content_within_limits(content: str, max_chars: int, max_bytes: int) -> bool:
    if max_chars > 0 and len(content) > max_chars:
        return False
    if max_bytes > 0 and utf8_byte_count(content) > max_bytes:
        return False
    return True


def render_fitted_wechat_html(
    markdown: str,
    title: str,
    brand: str,
    image_urls: dict[str, str],
    uploaded_images: list[dict[str, str]],
    hook_text: str,
    disclaimer: str,
    trailing_image_url: str,
    source_report_name: str,
    max_visible_chars: int,
    max_content_chars: int,
    max_content_bytes: int,
    outer_title: str = "",
    translator_name: str = "",
    complete_comments: bool = False,
) -> tuple[str, int, int, int]:
    image_limits = [len(uploaded_images)]
    # An article with admitted body art must not silently become contact-card
    # only when fitting the HTML limit. Preserve at least one body illustration.
    for value in ([2, 1] if uploaded_images else [0]):
        value = min(value, len(uploaded_images))
        if value not in image_limits:
            image_limits.append(value)
    visible_budgets = [
        max_visible_chars,
        min(max_visible_chars, 1600),
        min(max_visible_chars, 1200),
        min(max_visible_chars, 900),
        min(max_visible_chars, 650),
        min(max_visible_chars, 450),
        min(max_visible_chars, 300),
    ]
    visible_budgets = [value for idx, value in enumerate(visible_budgets) if value >= 200 and value not in visible_budgets[:idx]]

    last_content = ""
    last_visible = 0
    last_body_images = 0
    for image_limit in image_limits:
        body_images = [
            {
                "url": item["url"],
                "alt": item.get("token") or "chart",
                "source": item.get("source", ""),
                "context": item.get("context", ""),
                "attribution": item.get("attribution", ""),
            }
            for item in uploaded_images[:image_limit]
            if item.get("url")
        ]
        for visible_budget in visible_budgets:
            content, visible_text_chars, body_image_count = markdown_to_wechat_html(
                markdown,
                title,
                brand,
                image_urls,
                body_images,
                hook_text,
                disclaimer,
                trailing_image_url,
                source_report_name,
                visible_budget,
                max_content_chars,
                outer_title,
                translator_name,
                complete_comments,
            )
            last_content = content
            last_visible = visible_text_chars
            last_body_images = body_image_count
            if visible_text_chars <= max_visible_chars and content_within_limits(content, max_content_chars, max_content_bytes):
                return content, visible_text_chars, body_image_count, image_limit

    raise RuntimeError(
        "WeChat HTML still exceeds limits after compression: "
        f"chars={len(last_content)}, bytes={utf8_byte_count(last_content)}, "
        f"visible={last_visible}, body_images={last_body_images}, "
        f"max_chars={max_content_chars}, max_bytes={max_content_bytes}"
    )


def markdown_to_wechat_html(
    markdown: str,
    title: str,
    brand: str,
    image_urls: dict[str, str],
    body_images: list[dict[str, str]],
    hook_text: str,
    disclaimer: str,
    trailing_image_url: str,
    source_report_name: str,
    max_visible_chars: int,
    max_chars: int,
    outer_title: str = "",
    translator_name: str = "",
    complete_comments: bool = False,
) -> tuple[str, int, int]:
    markdown = clean_markdown(markdown)
    blocking_issues = [
        issue
        for issue in audit_wechat_article_markdown(markdown)
        if issue in {"forbidden_meta_section", "model_cta"}
    ]
    if blocking_issues:
        raise RuntimeError(f"WeChat article failed upload-time editorial guard: {blocking_issues}")
    title, _title_stock_changes = sanitize_wechat_stock_language(title, strict_wording=False)
    title = optimizer_clean_wechat_title(
        title,
        "",
        max_chars=CONTENT_HEADER_TITLE_MAX_CHARS,
        strict_wording=False,
    )
    title = trim_title_complete(title.replace("…", ""), CONTENT_HEADER_TITLE_MAX_CHARS, 8)
    title = repair_wechat_title_structure(title)
    if len(title) < 6:
        title = "公司情况更新"
    duplicate_title_refs = title_fingerprints(title, outer_title)
    keyword_terms = extract_wechat_keywords(f"{outer_title} {title}", f"{source_report_name}\n{markdown}", max_keywords=8)
    parts: list[str] = [brand_header_html(brand, title)]
    bridge = keyword_bridge_html(keyword_terms)
    if bridge:
        parts.append(bridge)
    paragraph: list[str] = []
    list_items: list[str] = []
    rendered_image_urls: set[str] = set()
    referenced_keys = referenced_markdown_image_keys(markdown)
    floating_images = [
        item
        for item in body_images
        if item.get("url") and (item.get("alt") or "") not in referenced_keys
    ]
    floating_image_index = 0
    selected_image_urls = [item["url"] for item in body_images if item.get("url")]
    selected_image_set = set(selected_image_urls)
    comment_blocks = {}
    reserved_chars = 0
    if complete_comments:
        for line in markdown.splitlines():
            if line.strip().startswith(">"):
                quote = normalize_space(line.strip()[1:])
                if is_explicit_portal_comment(quote):
                    block = portal_comment_html(quote).replace("<section ", '<section data-kc-analysis="1" ', 1)
                    visible = html.unescape(re.sub(r"<[^>]+>", "", block))
                    reserved_chars += len(re.sub(r"\s+", "", visible))
                    comment_blocks[quote] = block
    body_budget = max(0, max_visible_chars - reserved_chars)
    placement_budget = min(body_budget, max(visible_char_count(clean_markdown(markdown)), 1)) if body_budget else 0
    text_used = 0

    def remaining_chars() -> int:
        return max(0, body_budget - text_used)

    def fit_text(text: str, *, atomic: bool = False) -> str:
        nonlocal text_used
        if body_budget <= 0 or text_used >= body_budget:
            return ""
        count = visible_char_count(text)
        if count <= remaining_chars():
            text_used += count
            return text
        if atomic or remaining_chars() < 24:
            text_used = body_budget
            return ""
        fitted = truncate_complete_sentences(text, remaining_chars())
        text_used = body_budget
        return fitted

    def maybe_render_image(url: str, alt: str) -> None:
        if not url or url not in selected_image_set or url in rendered_image_urls:
            return
        # Cached image metadata can contain retired attribution/disclaimer HTML.
        # Displaying only the image keeps those annotations out of every render.
        parts.append(image_html(url, alt=alt))
        rendered_image_urls.add(url)

    def maybe_insert_floating_image(force: bool = False) -> None:
        nonlocal floating_image_index
        if floating_image_index >= len(floating_images):
            return
        item = floating_images[floating_image_index]
        url = item.get("url") or ""
        if not url or url in rendered_image_urls:
            floating_image_index += 1
            return
        threshold = placement_budget * (floating_image_index + 1) / (len(floating_images) + 1)
        if force or body_budget <= 0 or text_used >= threshold:
            parts.append(image_html(url, alt=item.get("context") or item.get("alt") or "报告配图"))
            rendered_image_urls.add(url)
            floating_image_index += 1

    def should_skip_body_text(text: str) -> bool:
        plain = strip_markdown_markup(text)
        if is_mid_article_cta_text(plain):
            return True
        return visible_char_count(plain) <= 90 and text_is_duplicate_title(plain, duplicate_title_refs)

    def flush_paragraph() -> None:
        nonlocal paragraph
        if paragraph:
            paragraph_text = strip_mid_article_cta_sentences(" ".join(paragraph))
            if should_skip_body_text(paragraph_text):
                paragraph = []
                return
            fitted = fit_text(paragraph_text)
            rendered = paragraph_html(fitted)
            if rendered:
                parts.append(rendered)
                maybe_insert_floating_image()
            paragraph = []

    def flush_list() -> None:
        nonlocal list_items
        if list_items:
            rendered_items = []
            for item in list_items:
                item = strip_mid_article_cta_sentences(item)
                if should_skip_body_text(item):
                    continue
                fitted = fit_text(item, atomic=True)
                if fitted:
                    rendered_items.append(fitted)
                if text_used >= body_budget:
                    break
            if rendered_items:
                body = "".join(f"<li>{inline_markdown(item, context='list')}</li>" for item in rendered_items)
                parts.append(f'<ul style="margin:10px 0 12px;padding-left:22px;line-height:1.7;color:#202631;font-size:16px;">{body}</ul>')
                maybe_insert_floating_image()
            list_items = []

    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            flush_paragraph()
            flush_list()
            continue

        if line.startswith(">"):
            flush_paragraph()
            flush_list()
            quote = normalize_space(re.sub(r"^>\s?", "", line))
            if quote in comment_blocks:
                parts.append(comment_blocks[quote])
                maybe_insert_floating_image()
                continue
            quote = strip_mid_article_cta_sentences(quote)
            if should_skip_body_text(quote):
                continue
            fitted = fit_text(quote)
            if fitted:
                parts.append(portal_comment_html(fitted) if is_explicit_portal_comment(quote) else blockquote_html(fitted))
                maybe_insert_floating_image()
            continue

        token_match = IMAGE_TOKEN_RE.fullmatch(line)
        md_image_match = MD_IMAGE_RE.fullmatch(line)
        if token_match:
            flush_paragraph()
            flush_list()
            token = f"[[PORTAL_IMAGE_{token_match.group(1)}]]"
            url = image_urls.get(token)
            maybe_render_image(url or "", token)
            maybe_insert_floating_image()
            continue
        if md_image_match:
            flush_paragraph()
            flush_list()
            ref = md_image_match.group(2).strip()
            url = image_urls.get(ref) or ref
            if url.startswith("http://") or url.startswith("https://"):
                maybe_render_image(url, md_image_match.group(1))
                maybe_insert_floating_image()
            continue

        if is_figure_meta_line(line):
            flush_paragraph()
            flush_list()
            continue

        heading = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading:
            flush_paragraph()
            flush_list()
            if should_skip_body_text(heading.group(2)):
                continue
            fitted = fit_text(heading.group(2), atomic=True)
            if fitted:
                parts.append(heading_html(len(heading.group(1)), fitted))
                maybe_insert_floating_image()
            continue

        bullet = re.match(r"^[-*]\s+(.+)$", line)
        if bullet:
            flush_paragraph()
            bullet_text = strip_mid_article_cta_sentences(bullet.group(1))
            if not should_skip_body_text(bullet_text):
                list_items.append(bullet_text)
            continue

        if should_skip_body_text(line):
            flush_paragraph()
            flush_list()
            continue
        paragraph.append(line)

    flush_paragraph()
    flush_list()
    while floating_image_index < len(floating_images):
        maybe_insert_floating_image(force=True)
    supplemental_images = [
        image_html(item["url"], alt=item.get("alt") or "报告配图")
        for item in body_images
        if item.get("url") and item["url"] not in rendered_image_urls
    ]
    tail = [*supplemental_images, footer_html(disclaimer, translator_name)]
    if trailing_image_url:
        tail.append(image_html(trailing_image_url, alt="KC桌面"))
    if source_report_name:
        tail.append(source_report_footer_html(source_report_name))
    # Very end of the article: one fixed public information line.
    tail.append(after_image_note_html(DEFAULT_AFTER_IMAGE_NOTE))
    content = compose_limited_html(parts, tail, max_chars, comment_blocks.values())
    total_visible = text_used + reserved_chars
    return content, total_visible, len(body_images)


def resolve_asset_path(report_dir: Path, raw_path: str) -> Path | None:
    raw = (raw_path or "").strip()
    if not raw:
        return None
    path = Path(raw)
    candidates = []
    if path.is_absolute():
        candidates.append(path)
    else:
        candidates.extend(
            [
                report_dir / raw,
                report_dir / "assets" / raw,
                Path.cwd() / raw,
            ]
        )
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def resolve_repo_asset_path(raw_path: str) -> Path | None:
    raw = (raw_path or "").strip()
    if not raw:
        return None
    if raw.startswith("https://github.com/") and "/blob/" in raw:
        raw = raw.split("/blob/", 1)[1].split("/", 1)[1]
    path = Path(raw)
    candidates = [path] if path.is_absolute() else [Path.cwd() / path, path]
    for candidate in candidates:
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def load_figure_paths(report_dir: Path) -> dict[str, Path]:
    manifest = read_json(report_dir / "figure_manifest.json")
    figures: dict[str, Path] = {}
    if not isinstance(manifest, list):
        return figures
    for item in manifest:
        if not isinstance(item, dict) or is_publication_furniture_metadata(item):
            continue
        token = str(item.get("token") or "")
        if not token:
            continue
        for key in ["relative_path", "path", "source_path"]:
            resolved = resolve_asset_path(report_dir, str(item.get(key) or ""))
            if resolved:
                figures[token] = resolved
                break
    return figures


def png_chunk(kind: bytes, data: bytes) -> bytes:
    import binascii

    checksum = binascii.crc32(kind + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", checksum)


def write_fallback_cover(path: Path, width: int = 1200, height: int = 675) -> None:
    bg = (247, 243, 232)
    ink = (20, 32, 51)
    gold = (201, 162, 39)
    rows = []
    for y in range(height):
        row = bytearray()
        for x in range(width):
            if x < 34 or 92 <= y < 114:
                color = gold
            elif y < 92:
                color = ink
            else:
                color = bg
            row.extend(color)
        rows.append(b"\x00" + bytes(row))
    raw = b"".join(rows)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + png_chunk(b"IHDR", ihdr)
        + png_chunk(b"IDAT", zlib.compress(raw, level=9))
        + png_chunk(b"IEND", b"")
    )


def save_wechat_cover_jpeg(source: Path, target: Path, target_width: int = WECHAT_COVER_WIDTH,
                          target_height: int = WECHAT_COVER_HEIGHT) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(source) as image:
        working = image.convert("RGB")
    width, height = working.size
    if width <= 0 or height <= 0:
        raise RuntimeError(f"Invalid cover dimensions for {source}: {width}x{height}")
    source_ratio = width / height
    target_ratio = target_width / target_height
    if source_ratio >= target_ratio:
        resized_height = target_height
        resized_width = max(target_width, round(resized_height * source_ratio))
    else:
        resized_width = target_width
        resized_height = max(target_height, round(resized_width / source_ratio))
    resized = working.resize((resized_width, resized_height), Image.Resampling.LANCZOS)
    left = max(0, (resized_width - target_width) // 2)
    top = max(0, (resized_height - target_height) // 2)
    cover = resized.crop((left, top, left + target_width, top + target_height))
    cover.save(target, format="JPEG", quality=88, optimize=True, progressive=True)
    return target


def prepare_cover_upload_image(path: Path, output_dir: Path, stem: str) -> Path:
    target = output_dir / "_assets" / f"{stem}_cover.jpg"
    try:
        return save_wechat_cover_jpeg(path, target)
    except Exception as exc:
        from free_editorial_images import bundled_fallback_image
        fallback, _metadata = bundled_fallback_image(output_dir / "_assets" / f"{stem}_fallback_cover.jpg", stem)
        log(f"Could not normalize cover image {path}: {exc}; using generated fallback cover.")
        return save_wechat_cover_jpeg(fallback, target)


def choose_cover_image(report_dir: Path, figure_paths: dict[str, Path], fallback_dir: Path,
                       uploaded_paths: list[Path] | None = None, *, session=None,
                       title: str = "", timeout: int = 15) -> Path:
    for path in source_chart_images(report_dir, require_verified=True):
        return path
    for token in sorted(figure_paths):
        path = figure_paths[token]
        if is_article_image_candidate(path):
            return path
    for path in uploaded_paths or []:
        if is_article_image_candidate(path):
            return path
    fallback_dir.mkdir(parents=True, exist_ok=True)
    target = fallback_dir / f"{report_dir.name}_fallback_cover.jpg"
    if session is not None:
        fallback, _metadata = download_editorial_image(
            session, title or report_dir.name, target, min(timeout, 15), index=0,
            cache_dir=fallback_dir / "licensed_image_cache")
        return fallback
    from free_editorial_images import bundled_fallback_image
    fallback, _metadata = bundled_fallback_image(target, title or report_dir.name)
    return fallback


def select_source_figure_items(report_dir: Path, figure_paths: dict[str, Path], markdown: str,
                              maximum: int) -> list[tuple[str, Path]]:
    """Keep all available original exhibits ahead of illustrative fallback.

    A translation may omit image tokens although its figure manifest is intact.
    Unreferenced figures are still offered to the normal inline-image renderer.
    """
    ordered_tokens = list(dict.fromkeys(f"[[PORTAL_IMAGE_{m.group(1)}]]" for m in IMAGE_TOKEN_RE.finditer(markdown)))
    ordered_tokens.extend(token for token in figure_paths if token not in ordered_tokens)
    items = [(token, figure_paths[token]) for token in ordered_tokens if token in figure_paths]
    items.extend((f"PORTAL_SOURCE_IMAGE_{i:03d}", path) for i, path in enumerate(source_chart_images(report_dir, require_verified=True), 1))
    selected = []; seen = set()
    for token, path in items:
        if len(selected) >= maximum:
            break
        if not is_article_image_candidate(path):
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest in seen:
            continue
        seen.add(digest); selected.append((token, path))
    return selected


def pollinations_context_snippets(markdown: str, title: str, count: int) -> list[str]:
    if count <= 0:
        return []
    candidates: list[str] = []
    current_heading = ""
    for raw in clean_markdown(markdown).splitlines():
        line = normalize_space(strip_markdown_markup(raw))
        if not line or is_figure_meta_line(line):
            continue
        if IMAGE_TOKEN_RE.search(raw) or MD_IMAGE_RE.search(raw):
            continue
        heading = re.match(r"^#{1,6}\s+(.+)$", raw.strip())
        if heading:
            current_heading = normalize_space(strip_markdown_markup(heading.group(1)))
            continue
        line = re.sub(r"^[-*>]\s*", "", line)
        if visible_char_count(line) < 28:
            continue
        context = f"{current_heading}：{line}" if current_heading else line
        candidates.append(truncate_visible_text(context, 90, suffix=""))
    if not candidates:
        return [normalize_space(strip_markdown_markup(title))] * count
    if len(candidates) <= count:
        return candidates + [candidates[-1]] * (count - len(candidates))
    if count == 1:
        return [candidates[len(candidates) // 2]]
    picks: list[str] = []
    for idx in range(count):
        pos = round(idx * (len(candidates) - 1) / (count - 1))
        picks.append(candidates[pos])
    return picks


def pollinations_prompt(title: str, index: int, context: str = "") -> str:
    topic = normalize_space(strip_markdown_markup(title)) or "global macro and industry research"
    section_context = normalize_space(strip_markdown_markup(context))
    angle = [
        "executive strategy briefing",
        "financial research insight",
        "market intelligence discussion",
    ][(index - 1) % 3]
    context_sentence = f" Specific section context: {section_context}." if section_context else ""
    prompt = (
        f"Premium editorial image for a Chinese financial research article about {topic}. "
        f"Scene type: {angle}.{context_sentence} Photorealistic business and market research visual, "
        "human-scale context, clean composition, sophisticated lighting, white, ink and gold accents, "
        "distinct from the other article images, no readable text, no logos, no watermarks, no abstract filler."
    )
    return " ".join(prompt.split())[:1000]


def pollinations_url(prompt: str) -> str:
    query = "?width=960&height=640&enhance=true&private=true&nologo=true&safe=true&model=flux"
    return POLLINATIONS_BASE_URL + quote(prompt, safe="") + query


def write_editorial_fallback_image(path: Path, title: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    width, height = 960, 640
    bg = (247, 243, 232)
    ink = (20, 32, 51)
    gold = (201, 162, 39)
    image = Image.new("RGB", (width, height), bg)
    draw = ImageDraw.Draw(image, "RGBA")
    for y in range(height):
        shade = int(18 * y / height)
        draw.line((0, y, width, y), fill=(max(0, bg[0] - shade), max(0, bg[1] - shade), max(0, bg[2] - shade)))
    draw.rectangle((0, 0, width, 92), fill=(*ink, 245))
    draw.rectangle((0, 92, width, 110), fill=(*gold, 230))
    for idx in range(7):
        x = 95 + idx * 122
        top = 220 + (idx % 3) * 34
        draw.rounded_rectangle((x, top, x + 54, 470), radius=12, outline=(*gold, 155), width=4)
        draw.ellipse((x + 12, top - 58, x + 42, top - 28), fill=(*ink, 90))
    for idx in range(5):
        y = 535 + idx * 18
        draw.line((110, y, 850, y), fill=(*ink, 48), width=4)
    image.save(path, format="JPEG", quality=86, optimize=True)


def save_optimized_jpeg(image: Image.Image, path: Path, max_bytes: int = WECHAT_UPLOADIMG_TARGET_BYTES) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    working = image.convert("RGB")
    working.thumbnail((1280, 1280), Image.Resampling.LANCZOS)
    quality = 88
    while True:
        working.save(path, format="JPEG", quality=quality, optimize=True, progressive=True)
        if path.stat().st_size < max_bytes:
            return path
        if quality > 58:
            quality -= 8
            continue
        width, height = working.size
        if width <= 640 or height <= 420:
            return path
        working = working.resize((int(width * 0.86), int(height * 0.86)), Image.Resampling.LANCZOS)
        quality = 82


def prepare_article_upload_image(path: Path, output_dir: Path, stem: str) -> Path:
    if path.suffix.lower() in {".jpg", ".jpeg", ".png"} and path.stat().st_size < WECHAT_UPLOADIMG_MAX_BYTES:
        return path
    target = output_dir / "_assets" / f"{stem}.jpg"
    with Image.open(path) as image:
        return save_optimized_jpeg(image, target)


def download_pollinations_image(
    session: requests.Session,
    prompt: str,
    target: Path,
    timeout: int,
    title: str,
) -> tuple[Path, str, str, str]:
    # Compatibility name retained for callers. The anonymous Pollinations
    # endpoint is retired; only generic, locally classified topics reach Commons.
    match = re.search(r"image_(\d+)", target.stem)
    index = int(match.group(1)) if match else 1
    path, metadata = download_editorial_image(
        session, title, target, min(timeout, 15), index=index,
        cache_dir=target.parent / "licensed_image_cache",
    )
    target.with_suffix(".image.json").write_text(json.dumps(metadata, ensure_ascii=False), encoding="utf-8")
    return path, metadata.get("source_url", ""), metadata["source"], metadata.get("reason", "")


def illustration_metadata(path: Path) -> dict[str, str]:
    sidecar = path.with_suffix(".image.json")
    if not sidecar.is_file():
        return {}
    metadata = json.loads(sidecar.read_text(encoding="utf-8"))
    return {**metadata, "attribution": attribution_html(metadata)}


def post_wechat_json(
    session: requests.Session,
    url: str,
    payload: dict[str, Any],
    timeout: int,
    max_attempts: int = WECHAT_REQUEST_MAX_ATTEMPTS,
) -> requests.Response:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    max_attempts = max(1, max_attempts)
    label = "wechat/json"

    for attempt in range(1, max_attempts + 1):
        try:
            response = session.post(
                url,
                data=body,
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=timeout,
            )
        except requests.RequestException as exc:
            if attempt >= max_attempts:
                # Requests exceptions can contain the complete token-bearing
                # URL. Neither the message nor its traceback belongs in logs.
                raise WeChatError(f"{label} request failed after {max_attempts} attempt(s): {type(exc).__name__}") from None
            sleep_before_wechat_retry(label, attempt, max_attempts, type(exc).__name__)
            continue

        if is_retryable_wechat_response(response) and attempt < max_attempts:
            sleep_before_wechat_retry(label, attempt, max_attempts, f"HTTP {response.status_code}")
            continue
        retryable_error = retryable_wechat_json_error(response)
        if retryable_error and attempt < max_attempts:
            sleep_before_wechat_retry(label, attempt, max_attempts, retryable_error)
            continue
        return response

    raise WeChatError(f"{label} request failed after {max_attempts} attempt(s)")


def get_stable_access_token(session: requests.Session, appid: str, secret: str, timeout: int) -> str:
    response = post_wechat_json(
        session,
        "https://api.weixin.qq.com/cgi-bin/stable_token",
        {"grant_type": "client_credential", "appid": appid, "secret": secret, "force_refresh": False},
        timeout,
        max_attempts=WECHAT_REQUEST_MAX_ATTEMPTS,
    )
    data = parse_wechat_json(response, "stable_token")
    token = data.get("access_token")
    if not token:
        raise WeChatError(f"stable_token did not return access_token: {data}")
    return str(token)


def parse_wechat_json(response: requests.Response, label: str) -> dict[str, Any]:
    try:
        # WeChat can return UTF-8 JSON with a text/* Content-Type. Requests then
        # assumes Latin-1, corrupting Chinese before title and footer checks.
        data = json.loads(response.content.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        raise WeChatError(f"{label} returned non-JSON response: HTTP {response.status_code} (expected UTF-8 JSON)") from None
    if not isinstance(data, dict):
        raise WeChatError(f"{label} returned non-object JSON response: HTTP {response.status_code}")
    errcode = data.get("errcode")
    if errcode not in (None, 0):
        raise WeChatError(
            f"{label} failed: errcode={errcode} errmsg={data.get('errmsg')}",
            errcode=int(errcode) if isinstance(errcode, int) or str(errcode).isdigit() else None,
            errmsg=str(data.get("errmsg") or ""),
        )
    if not 200 <= response.status_code < 300:
        raise WeChatError(f"{label} returned HTTP {response.status_code}")
    return data


def is_retryable_wechat_response(response: requests.Response) -> bool:
    return response.status_code in WECHAT_RETRYABLE_STATUS_CODES or 500 <= response.status_code < 600


def retryable_wechat_json_error(response: requests.Response) -> str:
    try:
        data = json.loads(response.content.decode("utf-8-sig"))
    except (UnicodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    errcode = data.get("errcode")
    if errcode in WECHAT_RETRYABLE_ERRCODES:
        return f"errcode={errcode} errmsg={data.get('errmsg')}"
    return ""


def retry_delay_seconds(attempt: int) -> float:
    delay = WECHAT_REQUEST_RETRY_BASE_SECONDS * (2 ** max(0, attempt - 1))
    return min(WECHAT_REQUEST_RETRY_MAX_SECONDS, delay)


def sleep_before_wechat_retry(label: str, attempt: int, max_attempts: int, reason: str) -> None:
    delay = retry_delay_seconds(attempt)
    log(f"{label}: attempt {attempt}/{max_attempts} failed ({reason}); retrying in {delay:.1f}s")
    time.sleep(delay)


def upload_wechat_file(
    session: requests.Session,
    url: str,
    path: Path,
    label: str,
    timeout: int,
) -> dict[str, Any]:
    mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    max_attempts = WECHAT_REQUEST_MAX_ATTEMPTS

    for attempt in range(1, max_attempts + 1):
        try:
            with path.open("rb") as handle:
                response = session.post(url, files={"media": (path.name, handle, mime)}, timeout=timeout)
        except requests.RequestException as exc:
            if attempt >= max_attempts:
                raise WeChatError(
                    f"{label} upload failed after {max_attempts} attempt(s) for {path}: {type(exc).__name__}"
                ) from None
            sleep_before_wechat_retry(label, attempt, max_attempts, type(exc).__name__)
            continue

        if is_retryable_wechat_response(response) and attempt < max_attempts:
            sleep_before_wechat_retry(label, attempt, max_attempts, f"HTTP {response.status_code}")
            continue

        try:
            return parse_wechat_json(response, label)
        except WeChatError as exc:
            if exc.errcode in WECHAT_RETRYABLE_ERRCODES and attempt < max_attempts:
                sleep_before_wechat_retry(label, attempt, max_attempts, exc.errmsg or str(exc))
                continue
            raise

    raise WeChatError(f"{label} upload failed after {max_attempts} attempt(s) for {path}")


def upload_article_image(session: requests.Session, access_token: str, path: Path, timeout: int) -> str:
    if path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
        raise WeChatError(f"Article image must be jpg/png for uploadimg: {path}")
    if path.stat().st_size >= 1024 * 1024:
        raise WeChatError(f"Article image exceeds uploadimg 1MB limit: {path}")
    url = f"https://api.weixin.qq.com/cgi-bin/media/uploadimg?access_token={access_token}"
    data = upload_wechat_file(session, url, path, "uploadimg", timeout)
    image_url = data.get("url")
    if not image_url:
        raise WeChatError(f"uploadimg did not return url for {path}: {data}")
    return str(image_url)


def upload_cover_material(session: requests.Session, access_token: str, path: Path, timeout: int) -> str:
    url = f"https://api.weixin.qq.com/cgi-bin/material/add_material?access_token={access_token}&type=image"
    data = upload_wechat_file(session, url, path, "add_material", timeout)
    media_id = data.get("media_id")
    if not media_id:
        raise WeChatError(f"add_material did not return media_id for {path}: {data}")
    return str(media_id)


def payload_article_titles(articles: list[dict[str, Any]]) -> list[str]:
    return [normalize_space(str(item.get("title") or "")) for item in articles if item.get("title")]


def payload_article_title_keys(articles: list[dict[str, Any]]) -> list[str]:
    return [draft_title_key(title) for title in payload_article_titles(articles)]


def visible_wechat_content_text(content: Any) -> str:
    text = re.sub(r"<[^>]+>", " ", html.unescape(str(content or "")))
    return normalize_space(text)


IMAGE_CREDIT_PARAGRAPH_RE = re.compile(r'<p\b[^>]*>.*?</p>', re.I | re.S)
MANAGED_IMAGE_ANNOTATION_RE = re.compile(
    r'<(?P<tag>p|div|section)\b[^>]*>(?:(?!<(?:p|div|section)\b).)*?</(?P=tag)>', re.I | re.S)
LEGACY_LOCAL_IMAGE_CAPTION = "主题示意图：Portal Suite 原创插画，非实拍或数据图。"


def managed_image_annotation_kind(value: str) -> str:
    """Recognize complete managed photo notes, never report/data source prose.

    WeChat can discard data/class attributes and wrap text in spans. Match the
    full old text after typography normalization, rather than trusting a marker
    or deleting arbitrary paragraphs containing words such as 图片来源.
    """
    if '<!--' in value or any(tag.lower() not in {'p','div','section','span','em','strong','b','i','u','br','a'}
                              for tag in re.findall(r'</?\s*([a-z][\w:-]*)\b', value, re.I)):
        return ""
    plain = unicodedata.normalize("NFKC", visible_wechat_content_text(value)).translate(
        str.maketrans("題圖創畫實數據與縮報來許權", "题图创画实数据与缩报来许权"))
    compact = re.sub(r"[\s:：,，;；。.!！·/]+", "", plain).casefold()
    if re.fullmatch(r"主题(?:示意图|配图)portalsuite原创插画(?:非实拍或数据图)?", compact):
        return "local_editorial"
    if re.fullmatch(r"主题配图:.{1,240}\s*/\s*Wikimedia Commons\s*/\s*[^;]{1,80};"
                    r"已裁剪与缩放,非报告原图[。.]?(?:\s*图片来源(?::https?://[^\s<>]{1,2048})?"
                    r"\s*·\s*许可(?::https?://[^\s<>]{1,2048})?)?", plain, re.I):
        return "commons"
    return ""


def strip_managed_image_annotations(content: Any) -> str:
    return MANAGED_IMAGE_ANNOTATION_RE.sub(
        lambda match: "" if managed_image_annotation_kind(match.group(0)) else match.group(0),
        str(content or ""))


COMMONS_IMAGE_CREDIT_CAPTION = (
    r"(?P<caption>主题配图：.{1,240} / Wikimedia Commons / "
    r"(?P<license>CC0 1\.0|CC BY (?P<version>2\.0|2\.5|3\.0|4\.0))"
    r"；已裁剪与缩放，非报告原图。)"
)


def _generated_image_credit_parts(paragraph: str) -> tuple[str, list[str], list[str]] | None:
    """Parse only the marked paragraph and its optional anchor children."""
    class Credit(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.root: dict[str, str | None] = {}
            self.parts: list[str] = []
            self.links: list[str] = []
            self.link_texts: list[str] = []
            self.active_link: list[str] | None = None
            self.invalid = False
            self.p_count = 0

        def handle_starttag(self, tag, attrs):
            values = dict(attrs)
            if tag == "p":
                self.p_count += 1
                self.root = values
            elif tag == "a":
                if self.active_link is not None:
                    self.invalid = True
                self.active_link = []
                self.links.append(str(values.get("href") or ""))
            else:
                self.invalid = True

        def handle_data(self, data):
            self.parts.append(data)
            if self.active_link is not None:
                self.active_link.append(data)

        def handle_endtag(self, tag):
            if tag == "a":
                if self.active_link is None:
                    self.invalid = True
                else:
                    self.link_texts.append(normalize_space("".join(self.active_link)))
                    self.active_link = None

        def handle_comment(self, _data):
            self.invalid = True

    parsed = Credit()
    parsed.feed(paragraph)
    parsed.close()
    if (parsed.invalid or parsed.active_link is not None or parsed.p_count != 1 or parsed.root.get("data-editorial-credit") != "1"
            or "image-credit" not in str(parsed.root.get("class") or "").split()):
        return None
    return normalize_space("".join(parsed.parts)), parsed.links, parsed.link_texts


def legacy_stripped_commons_credit(paragraph: str) -> bool:
    """Identify the observed link-stripped credit for prose identity only.

    It has lost source/license URLs and MUST NOT pass media acceptance. Repair
    replaces its adjacent photo and entire credit rather than inventing a URL.
    """
    parsed = _generated_image_credit_parts(paragraph)
    return bool(parsed and not parsed[1] and re.fullmatch(
        COMMONS_IMAGE_CREDIT_CAPTION + r" 图片来源 · 许可", parsed[0]))


def generated_image_credit_signature(paragraph: str) -> tuple[str, tuple[str, ...]] | None:
    """Recognize complete credits, including URLs that survive WeChat stripping."""
    parsed = _generated_image_credit_parts(paragraph)
    if parsed is None:
        return None
    text, links, link_texts = parsed
    if text == LEGACY_LOCAL_IMAGE_CAPTION and not links:
        return text, ()
    match = re.fullmatch(COMMONS_IMAGE_CREDIT_CAPTION + r" 图片来源 · 许可", text)
    if match:
        if len(links) != 2 or link_texts != ["图片来源", "许可"]:
            return None
    else:
        match = re.fullmatch(COMMONS_IMAGE_CREDIT_CAPTION
            + r" 图片来源：(?P<source>[^\s<>]{1,2048}) · 许可：(?P<license_url>[^\s<>]{1,2048})", text)
        if not match:
            return None
        visible_urls = [match["source"], match["license_url"]]
        # A client may make the visible URLs clickable. Any supplied href must
        # still equal the visible URI; a misleading/missing destination fails.
        if links and (links != visible_urls or link_texts != visible_urls):
            return None
        links = visible_urls
    try:
        source, license_url = (urlsplit(url) for url in links)
        if any(part.scheme != "https" or part.username or part.password or part.port not in (None, 443) or part.fragment or part.query for part in (source, license_url)):
            return None
        if source.hostname != "commons.wikimedia.org" or not source.path.startswith("/wiki/File:") or len(source.path) <= len("/wiki/File:"):
            return None
        license_path = "/publicdomain/zero/1.0/" if match["license"] == "CC0 1.0" else f"/licenses/by/{match['version']}/"
        if license_url.hostname != "creativecommons.org" or license_url.path != license_path:
            return None
    except ValueError:
        return None
    # Old linked credits and the new visible-URI representation have exactly
    # the same identity, including author, license and both complete URLs.
    return match["caption"] + " 图片来源 · 许可", tuple(links)


def generated_image_credits(content: Any) -> list[tuple[str, tuple[str, ...]]]:
    return [signature for match in IMAGE_CREDIT_PARAGRAPH_RE.finditer(str(content or ""))
            if (signature := generated_image_credit_signature(match.group(0))) is not None]


def article_prose_text(content: Any) -> str:
    """Exclude complete credits and the exact observed link-stripped legacy form.

    The legacy form is prose-only compatibility: the media contract rejects it
    until its image and attribution are replaced. Other malformed credits,
    generic paragraphs and manually added notes remain in article identity.
    """
    stripped = IMAGE_CREDIT_PARAGRAPH_RE.sub(
        lambda match: "" if (generated_image_credit_signature(match.group(0)) is not None
            or legacy_stripped_commons_credit(match.group(0))) else match.group(0),
        str(content or ""),
    )
    return visible_wechat_content_text(stripped)


def commentary_readback(content, expected):
    """Verify the complete new editorial block even when WeChat removes HTML attributes."""
    sections = re.findall(r'<section\b[^>]*\bdata-kc-analysis="1"[^>]*>(.*?)</section>', expected, re.S)
    if not sections:
        return {}
    compact = lambda text: re.sub(r"\s+", "", visible_wechat_content_text(text))
    actual_text = compact(content)
    actual_links = {}
    class Anchors(HTMLParser):
        label, target = None, None
        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.label, self.target = [], dict(attrs).get("href")
        def handle_data(self, data):
            if self.label is not None:
                self.label.append(data)
        def handle_endtag(self, tag):
            if tag == "a" and self.label is not None:
                actual_links.setdefault(compact("".join(self.label)), []).append(self.target)
                self.label = None
    parser = Anchors()
    parser.feed(content)
    parser.close()
    text_matches = all(compact(section) in actual_text for section in sections)
    stripped, links_match = False, True
    for section in sections:
        for expected_href, label in re.findall(r'<a href="([^"]+)">([^<]+)</a>', section):
            read_hrefs = actual_links.get(compact(label), [])
            stripped |= not any(read_hrefs)
            links_match &= all(not href or href == html.unescape(expected_href) for href in read_hrefs)
    return {"commentary_text_matches": text_matches, "commentary_reference_matches": links_match,
            "commentary_reference_href_stripped": stripped}


def flash_text_segments(content):
    # WeChat may add spans or drop custom attributes. Keep the words on each
    # side of an inline picture so draft/get can verify layout after upload.
    return [re.sub(r"\s+", "", visible_wechat_content_text(part)).replace(PUBLIC_SITE_HOST_PLACEHOLDER, PUBLIC_SITE_HOST)
            for part in re.split(r"<img\b[^>]*>", str(content or ""), flags=re.I)]


def wechat_editorial_contract_check(
    article: dict[str, Any],
    expected_article: dict[str, Any] | None = None,
) -> dict[str, Any]:
    content_text = visible_wechat_content_text(article.get("content"))
    expected_text = visible_wechat_content_text((expected_article or {}).get("content"))
    actual_translator_match = re.search(r"撰稿\s*[：:]\s*([A-Za-z][A-Za-z'-]{0,39})", content_text)
    expected_translator_match = re.search(r"撰稿\s*[：:]\s*([A-Za-z][A-Za-z'-]{0,39})", expected_text)
    actual_translator = actual_translator_match.group(1) if actual_translator_match else ""
    expected_translator = expected_translator_match.group(1) if expected_translator_match else ""
    expected_author = normalize_space(str((expected_article or {}).get("author") or AUTHOR))
    author = normalize_space(str(article.get("author") or ""))
    translator_matches = bool(actual_translator) and (
        bool(expected_translator) and actual_translator == expected_translator
        if expected_article is not None
        else actual_translator in TRANSLATION_VOLUNTEER_NAMES
    )
    checks = {
        "author": author,
        "translator_name": actual_translator,
        "author_matches": author == expected_author,
        "opening_matches": content_text.startswith(BRAND),
        "disclaimer_present": BOTTOM_DISCLAIMER in content_text,
        "translator_matches": translator_matches,
        "editor_present": f"责编：{EDITOR_NAME}" in content_text,
        "layout_editor_present": f"排版：{LAYOUT_EDITOR_NAME}" in content_text,
    }
    checks.update(commentary_readback(str(article.get("content") or ""), str((expected_article or {}).get("content") or "")))
    if 'data-kc-flash="1"' in str((expected_article or {}).get("content") or ""):
        checks["flash_prose_matches"] = (
            "".join(flash_text_segments(article.get("content"))) ==
            "".join(flash_text_segments(expected_article["content"]))
        )
    checks["matches"] = checks.get("flash_prose_matches", True) and all(
        checks[key]
        for key in (
            "author_matches",
            "opening_matches",
            "disclaimer_present",
            "translator_matches",
            "editor_present",
            "layout_editor_present",
        )
    ) and checks.get("commentary_text_matches", True) and checks.get("commentary_reference_matches", True)
    return checks


def draft_news_items(container: dict[str, Any]) -> list[dict[str, Any]]:
    candidates: list[Any] = []
    content = container.get("content")
    if isinstance(content, dict):
        candidates.extend([content.get("news_item"), content.get("articles")])
    candidates.extend([container.get("news_item"), container.get("articles")])
    for candidate in candidates:
        if isinstance(candidate, list):
            return [item for item in candidate if isinstance(item, dict)]
    return []


def batchget_recent_drafts(session: requests.Session, access_token: str, timeout: int, limit: int = 100) -> list[dict[str, Any]]:
    drafts: list[dict[str, Any]] = []
    page_size = 20
    for offset in range(0, max(1, limit), page_size):
        response = post_wechat_json(
            session,
            f"https://api.weixin.qq.com/cgi-bin/draft/batchget?access_token={access_token}",
            {"offset": offset, "count": min(page_size, limit - offset), "no_content": 0},
            timeout,
            max_attempts=WECHAT_REQUEST_MAX_ATTEMPTS,
        )
        data = parse_wechat_json(response, "draft/batchget")
        items = data.get("item")
        if items is None and data.get("total_count") == 0:
            items = []
        if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
            raise WeChatError("draft/batchget returned malformed draft list; refusing to assume it is empty")
        if not items:
            if offset == 0 and data.get("total_count", 0) != 0:
                raise WeChatError("draft/batchget returned an empty list with nonzero total_count")
            break
        for item in items:
            media_id = item.get("media_id")
            content = item.get("content") if isinstance(item.get("content"), dict) else item
            news_items = content.get("news_item", content.get("articles"))
            if (
                not isinstance(media_id, str) or not media_id.strip()
                or not isinstance(news_items, list) or not news_items
                or any(
                    not isinstance(news, dict)
                    or not isinstance(news.get("title"), str) or not news["title"].strip()
                    or not isinstance(news.get("content"), str) or not news["content"].strip()
                    for news in news_items
                )
            ):
                raise WeChatError("draft/batchget returned incomplete draft content with no_content=0; refusing to assume no matching draft exists")
        drafts.extend(item for item in items if isinstance(item, dict))
        total_count = data.get("total_count")
        if isinstance(total_count, int) and offset + len(items) >= total_count:
            break
        if len(drafts) >= limit:
            break
    return drafts[:limit]


def find_recent_draft_by_titles(
    session: requests.Session,
    access_token: str,
    expected_titles: list[str],
    timeout: int,
    limit: int = 100,
    expected_articles: list[dict[str, Any]] | None = None,
) -> str:
    if not expected_titles:
        return ""
    expected_keys = [draft_title_key(title) for title in expected_titles]
    # A failed lookup is not proof that no draft exists. Stop rather than
    # allowing an API read failure to create a duplicate.
    recent_items = batchget_recent_drafts(session, access_token, timeout, limit=limit)
    for item in recent_items:
        if not isinstance(item, dict):
            continue
        media_id = str(item.get("media_id") or "")
        news_items = draft_news_items(item)
        titles = [normalize_space(str(news.get("title") or "")) for news in news_items]
        title_keys = [draft_title_key(title) for title in titles]
        matches_editorial_contract = True
        if expected_articles is not None:
            matches_editorial_contract = (
                len(news_items) == len(expected_articles)
                and all(
                    wechat_editorial_contract_check(actual, expected)["matches"]
                    for actual, expected in zip(news_items, expected_articles)
                )
            )
        if media_id and title_keys == expected_keys and matches_editorial_contract:
            return media_id
    return ""


def recover_draft_after_ambiguous_add(
    session: requests.Session,
    access_token: str,
    articles: list[dict[str, Any]],
    timeout: int,
) -> str:
    expected_titles = payload_article_titles(articles)
    for attempt in range(1, 4):
        time.sleep(min(2.0 * attempt, 5.0))
        media_id = find_recent_draft_by_titles(
            session,
            access_token,
            expected_titles,
            timeout,
            expected_articles=articles,
        )
        if media_id:
            log(f"Recovered draft/add media_id from recent drafts after ambiguous response: {media_id}")
            return media_id
    return ""


def add_draft(session: requests.Session, access_token: str, articles: list[dict[str, Any]], timeout: int) -> str:
    if any(draft_article_reason(article) for article in articles):
        raise WeChatError("WeChat draft excluded: " + JEFFERIES_SKIP)
    url = f"https://api.weixin.qq.com/cgi-bin/draft/add?access_token={access_token}"
    payload = {"articles": articles}
    max_attempts = WECHAT_REQUEST_MAX_ATTEMPTS
    for attempt in range(1, max_attempts + 1):
        try:
            response = post_wechat_json(session, url, payload, timeout, max_attempts=1)
            data = parse_wechat_json(response, "draft/add")
            media_id = data.get("media_id")
            if not isinstance(media_id, str) or not media_id.strip():
                raise WeChatError(f"draft/add did not return media_id: {data}")
            return media_id
        except WeChatError as exc:
            ambiguous = exc.errcode is None and any(
                marker in str(exc)
                for marker in ("non-JSON response", "non-object JSON", "request failed", "did not return media_id", "returned HTTP")
            )
            if ambiguous:
                media_id = recover_draft_after_ambiguous_add(session, access_token, articles, timeout)
                if media_id:
                    return media_id
                # A read that does not yet show the accepted write cannot
                # authorize another POST. Leave recovery to the durable receipt.
                raise WeChatError("draft/add outcome is unknown; refusing another submission") from None
            if is_article_size_error(exc) or attempt >= max_attempts:
                raise
            if exc.errcode not in WECHAT_RETRYABLE_ERRCODES and not ambiguous:
                raise
            sleep_before_wechat_retry("draft/add", attempt, max_attempts, exc.errmsg or str(exc))
    raise WeChatError(f"draft/add failed after {max_attempts} attempt(s)")


def get_draft(session: requests.Session, access_token: str, media_id: str, timeout: int) -> dict[str, Any]:
    response = post_wechat_json(
        session,
        f"https://api.weixin.qq.com/cgi-bin/draft/get?access_token={access_token}",
        {"media_id": media_id},
        timeout,
        # verify_draft_get owns the readback retry budget, including malformed
        # JSON and temporarily incomplete content, so do not multiply retries.
        max_attempts=1,
    )
    return parse_wechat_json(response, "draft/get")


def wechat_content_images(content: Any) -> list[tuple[str, str]]:
    class Images(HTMLParser):
        def __init__(self) -> None:
            super().__init__(convert_charrefs=True)
            self.images: list[tuple[str, str]] = []

        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            if tag.lower() == "img":
                attributes = dict(attrs)
                url = str(attributes.get("data-src") or attributes.get("src") or "")
                self.images.append((url, str(attributes.get("alt") or "")))

    parser = Images()
    parser.feed(str(content or ""))
    return parser.images


def wechat_image_url_identity(url: str) -> str:
    if not str(url).strip():
        return ""
    parts = urlsplit(html.unescape(url))
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return ""
    # WeChat may return HTTPS and a resized qpic rendition of the same upload.
    if parts.hostname in {"mmbiz.qpic.cn", "mmbiz.qlogo.cn"}:
        path = re.sub(r"/(?:0|640|1080)$", "", parts.path)
        return f"{parts.hostname}{path}"
    return f"{parts.netloc.lower()}{parts.path}?{parts.query}"


COVER_CROP_FIELDS = (("pic_crop_235_1", "2.35_1"), ("pic_crop_1_1", "1_1"))


def _crop_coordinates(values: list[Any]) -> tuple[Decimal, ...]:
    if len(values) != 4:
        raise ValueError("Cover crop must have four coordinates")
    coordinates = []
    for value in values:
        if type(value) not in (str, int, float) or len(str(value)) > 32:
            raise ValueError("Invalid cover crop coordinate type")
        if isinstance(value, str) and not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
            raise ValueError("Invalid cover crop coordinate string")
        try:
            coordinate = Decimal(str(value))
        except InvalidOperation as error:
            raise ValueError("Invalid cover crop coordinate") from error
        if not coordinate.is_finite() or not 0 <= coordinate <= 1:
            raise ValueError("Cover crop coordinate outside image")
        coordinates.append(coordinate)
    x1, y1, x2, y2 = coordinates
    if x1 >= x2 or y1 >= y2:
        raise ValueError("Cover crop rectangle is empty or reversed")
    return tuple(coordinates)


def expected_cover_crops(expected: dict[str, Any] | None) -> dict[str, tuple[Decimal, ...]]:
    crops = {}
    for field, ratio in COVER_CROP_FIELDS:
        if field in (expected or {}):
            value = expected[field]
            if not isinstance(value, str) or len(value) > 128:
                raise ValueError("Invalid expected cover crop")
            crops[ratio] = _crop_coordinates(value.split("_"))
    return crops


def wechat_cover_crop_contract_check(article: dict[str, Any], expected: dict[str, Any] | None) -> dict[str, Any]:
    """Verify explicit source crops from GET cover_info, never echoed inputs.

    Missing source crop inputs intentionally preserve older/default-crop
    contracts. Numeric strings and JSON numbers compare as exact decimals.
    """
    try:
        wanted = expected_cover_crops(expected)
    except ValueError:
        return {"matches": False, "expected_valid": False, "expected_crop_count": 0}
    result = {"matches": True, "expected_valid": True, "expected_crop_count": len(wanted)}
    if not wanted:
        return result
    cover = article.get("cover_info")
    rows = cover.get("crop_percent_list") if isinstance(cover, dict) else None
    found = {}
    try:
        if not isinstance(rows, list) or not 0 < len(rows) <= 16:
            raise ValueError("Missing or invalid returned cover crop inventory")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("ratio"), str) or row["ratio"] in found:
                raise ValueError("Ambiguous returned cover crop ratio")
            ratio = row["ratio"]
            found[ratio] = (_crop_coordinates([row.get(key) for key in ("x1", "y1", "x2", "y2")])
                            if ratio in wanted else None)
        result["matches"] = all(found.get(ratio) == crop for ratio, crop in wanted.items())
    except ValueError:
        result["matches"] = False
    return result


def dry_run_draft_response(articles: list[dict[str, Any]]) -> dict[str, Any]:
    """Simulate GET crop representation only for the explicit dry-run path."""
    rows = []
    for article in articles:
        row = dict(article)
        if expected_cover_crops(article):
            row["cover_info"] = {"crop_percent_list": [
                dict(zip(("ratio", "x1", "y1", "x2", "y2"), (ratio, *article[field].split("_"))))
                for field, ratio in COVER_CROP_FIELDS if field in article]}
        rows.append(row)
    return {"news_item": rows}


def wechat_media_contract_check(article: dict[str, Any], expected: dict[str, Any] | None) -> dict[str, Any]:
    actual_images = wechat_content_images(article.get("content"))
    expected_images = wechat_content_images((expected or {}).get("content"))
    actual_urls = [wechat_image_url_identity(url) for url, _alt in actual_images]
    expected_urls = [wechat_image_url_identity(url) for url, _alt in expected_images]
    expected_thumb = str((expected or {}).get("thumb_media_id") or "")
    matches_cover = not expected_thumb or str(article.get("thumb_media_id") or "") == expected_thumb
    matches_images = expected is None or (
        len(actual_urls) == len(expected_urls)
        and all(actual_urls) and all(expected_urls) and actual_urls == expected_urls
    )
    positions_match = True
    if 'data-kc-flash="1"' in str((expected or {}).get("content") or ""):
        positions_match = flash_text_segments(article.get("content")) == flash_text_segments(expected["content"])
    crop_check = wechat_cover_crop_contract_check(article, expected)
    footer_count = sum(alt == "KC桌面" for _url, alt in expected_images)
    mid_count = sum(alt == "KC桌面·知识星球" for _url, alt in expected_images)
    actual_credits = generated_image_credits(article.get("content"))
    expected_credits = generated_image_credits((expected or {}).get("content"))
    actual_incomplete = sum(legacy_stripped_commons_credit(match.group(0))
        for match in IMAGE_CREDIT_PARAGRAPH_RE.finditer(str(article.get("content") or "")))
    expected_incomplete = sum(legacy_stripped_commons_credit(match.group(0))
        for match in IMAGE_CREDIT_PARAGRAPH_RE.finditer(str((expected or {}).get("content") or "")))
    matches_credits = not actual_incomplete and not expected_incomplete and (
        expected is None or actual_credits == expected_credits)
    return {
        "matches": matches_cover and matches_images and positions_match and matches_credits and crop_check["matches"],
        "matches_image_positions": positions_match,
        "matches_cover": matches_cover,
        "matches_cover_crop": crop_check["matches"],
        "expected_cover_crop_count": crop_check["expected_crop_count"],
        "matches_inline_images": matches_images,
        "matches_image_credits": matches_credits,
        "image_credit_count": len(actual_credits),
        "expected_image_credit_count": len(expected_credits),
        "incomplete_image_credit_count": actual_incomplete,
        "expected_incomplete_image_credit_count": expected_incomplete,
        "image_count": len(actual_images),
        "expected_image_count": len(expected_images),
        "expected_body_image_count": len(expected_images) - footer_count - mid_count,
        "expected_mid_image_count": mid_count,
        "expected_trailing_image_count": footer_count,
    }


def repair_existing_draft_media(
    session: requests.Session, access_token: str, media_id: str,
    data: dict[str, Any], expected_articles: list[dict[str, Any]], timeout: int,
) -> list[int]:
    """Update media in the exact existing draft only while all prose is unchanged.

    A retry can reupload media and obtain new URLs/IDs. Text-only draft identity
    must continue to prevent duplicates, but is not sufficient media acceptance.
    Do not overwrite a user's edited title, author, or body to repair images.
    """
    actual_articles = draft_news_items(data)
    if len(actual_articles) != len(expected_articles) or any(
        str(actual.get("title") or "") != str(expected.get("title") or "")
        or str(actual.get("author") or "") != str(expected.get("author") or "")
        or article_prose_text(actual.get("content")) != article_prose_text(expected.get("content"))
        for actual, expected in zip(actual_articles, expected_articles)
    ):
        return []
    if any(not wechat_cover_crop_contract_check({}, expected)["expected_valid"] for expected in expected_articles):
        return []  # Invalid expected inputs must never be submitted as a repair.
    repaired = []
    for index, (actual, expected) in enumerate(zip(actual_articles, expected_articles)):
        if wechat_media_contract_check(actual, expected)["matches"]:
            continue
        # Keep unrelated existing metadata; only replace cover/content media.
        update = {key: actual[key] for key in ("title", "author", "digest", "content_source_url", "need_open_comment", "only_fans_can_comment") if key in actual}
        update.update(content=expected.get("content", ""), thumb_media_id=expected.get("thumb_media_id", ""))
        update.update({field: expected[field] for field, _ratio in COVER_CROP_FIELDS if field in expected})
        response = post_wechat_json(session,
            f"https://api.weixin.qq.com/cgi-bin/draft/update?access_token={access_token}",
            {"media_id": media_id, "index": index, "articles": update}, timeout,
            max_attempts=1)
        result = parse_wechat_json(response, "draft/update media")
        if result.get("errcode") != 0:
            raise WeChatError("draft/update media did not confirm success")
        repaired.append(index)
    return repaired


def summarize_draft_get_response(
    data: dict[str, Any],
    expected_article_count: int,
    expected_articles: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    news_items = data.get("news_item")
    if not isinstance(news_items, list):
        news_items = data.get("articles")
    if not isinstance(news_items, list):
        news_items = []

    titles = [
        normalize_space(str(item.get("title") or ""))
        for item in news_items
        if isinstance(item, dict)
    ]
    article_count = len(news_items)
    contract_checks = [
        wechat_editorial_contract_check(
            item,
            expected_articles[index] if expected_articles is not None and index < len(expected_articles) else None,
        )
        for index, item in enumerate(news_items)
        if isinstance(item, dict)
    ]
    matches_editorial_contract = (
        len(contract_checks) == article_count
        and article_count == expected_article_count
        and (expected_articles is None or len(expected_articles) == article_count)
        and all(item["matches"] for item in contract_checks)
    )
    matches_expected_article_count = article_count == expected_article_count
    matches_expected_titles = (
        expected_articles is None
        or titles == payload_article_titles(expected_articles)
    )
    media_checks = [wechat_media_contract_check(item, expected_articles[index] if expected_articles is not None and index < len(expected_articles) else None)
                    for index, item in enumerate(news_items) if isinstance(item, dict)]
    matches_media_contract = len(media_checks) == article_count and all(item["matches"] for item in media_checks)
    return {
        "ok": matches_expected_article_count and matches_editorial_contract and matches_expected_titles and matches_media_contract,
        "article_count": article_count,
        "expected_article_count": expected_article_count,
        "matches_expected_article_count": matches_expected_article_count,
        "matches_expected_titles": matches_expected_titles,
        "matches_editorial_contract": matches_editorial_contract,
        "matches_media_contract": matches_media_contract,
        "media_contract": media_checks,
        "editorial_contract": contract_checks,
        "titles": titles,
        "create_time": data.get("create_time"),
        "update_time": data.get("update_time"),
    }


def verify_draft_get(
    session: requests.Session,
    access_token: str,
    media_id: str,
    timeout: int,
    expected_article_count: int,
    expected_articles: list[dict[str, Any]] | None = None,
    repair_media: bool = False,
) -> dict[str, Any]:
    max_attempts = 3
    repair_attempted = False
    repaired_indices: list[int] = []
    for attempt in range(1, max_attempts + 1):
        retryable = True
        try:
            data = get_draft(session, access_token, media_id, timeout)
            summary = summarize_draft_get_response(
                data,
                expected_article_count,
                expected_articles,
            )
            if (repair_media and expected_articles is not None and not repair_attempted and
                    summary["matches_editorial_contract"] and summary["matches_expected_titles"] and
                    not summary["matches_media_contract"]):
                repair_attempted = True
                repaired_indices = repair_existing_draft_media(session, access_token, media_id, data, expected_articles, timeout)
                if repaired_indices:
                    summary = summarize_draft_get_response(get_draft(session, access_token, media_id, timeout), expected_article_count, expected_articles)
        except WeChatError as exc:
            summary = {
                "ok": False,
                "expected_article_count": expected_article_count,
                "errcode": exc.errcode,
                "errmsg": exc.errmsg,
                "error": str(exc),
            }
            retryable = exc.errcode is None or exc.errcode in WECHAT_RETRYABLE_ERRCODES
        summary["attempts"] = attempt
        summary["media_repair_attempted"] = repair_attempted
        summary["media_repaired_indices"] = repaired_indices
        if summary["ok"]:
            log(f"Verified draft/get: media_id={media_id} articles={summary['article_count']}/{expected_article_count} editorial_contract=True")
            return summary
        if not retryable or attempt == max_attempts:
            break
        sleep_before_wechat_retry("draft/get verification", attempt, max_attempts, summary.get("error") or "returned content does not match expected articles")
    log(f"Draft get verification FAILED: media_id={media_id} articles={summary.get('article_count', 'unknown')}/{expected_article_count} editorial_contract={summary.get('matches_editorial_contract', False)}")
    return summary


def draft_group_key(articles: list[dict[str, Any]], *, account: str | None = None) -> str:
    """Identify the source text even when a retry reuploads image media."""
    identity = [
        {
            "title": item.get("title", ""),
            "author": item.get("author", ""),
            "text": article_prose_text(item.get("content")),
        }
        for item in articles
    ]
    raw = json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")
    if account is not None:
        raw = account.encode() + b"\0" + raw
    return hashlib.sha256(raw).hexdigest()


def draft_submission_receipt(output_dir: Path, public_articles: list[dict[str, Any]],
                             *, account_id: str, account: str | None = None) -> dict[str, Any]:
    key = draft_group_key(public_articles, account=account)
    path = output_dir / f"draft_submission_{key}.json"
    if not path.exists():
        return {}
    receipt = read_json(path)
    fingerprint = hashlib.sha256(account_id.strip().encode("utf-8")).hexdigest()
    if (not account_id.strip() or not isinstance(receipt, dict)
            or receipt.get("schema_version") != 1 or receipt.get("group_key") != key
            or receipt.get("account_fingerprint") != fingerprint
            or receipt.get("article_count") != len(public_articles)
            or receipt.get("titles") != payload_article_titles(public_articles)
            or receipt.get("status") not in {"add_in_flight", "add_outcome_unknown", "accepted", "rejected"}
            or (receipt.get("status") == "accepted" and
                (not isinstance(receipt.get("media_id"), str) or not receipt["media_id"].strip()))
            or (receipt.get("status") != "accepted" and "media_id" in receipt)):
        raise WeChatError("Draft submission receipt is invalid or belongs to another account")
    return receipt


def checkpoint_draft_submission(output_dir: Path, public_articles: list[dict[str, Any]],
                                status: str, *, account_id: str, media_id: str = "",
                                errcode: int | None = None, account: str | None = None) -> dict[str, Any]:
    if not account_id.strip():
        raise WeChatError("An account identity is required for a draft submission receipt")
    if (status not in {"add_in_flight", "add_outcome_unknown", "accepted", "rejected"}
            or (status == "accepted" and (not isinstance(media_id, str) or not media_id.strip()))):
        raise WeChatError("Invalid draft submission checkpoint state")
    key = draft_group_key(public_articles, account=account)
    receipt = {"schema_version": 1, "group_key": key,
               "account_fingerprint": hashlib.sha256(account_id.strip().encode("utf-8")).hexdigest(),
               "article_count": len(public_articles), "titles": payload_article_titles(public_articles),
               "status": status}
    if status == "accepted":
        receipt["media_id"] = media_id
    if errcode is not None:
        receipt["errcode"] = errcode
    path = output_dir / f"draft_submission_{key}.json"
    temporary = path.with_suffix(".json.tmp")
    write_json(temporary, receipt)
    temporary.replace(path)
    return receipt


def add_draft_with_checkpoint(session: requests.Session, access_token: str, articles: list[dict[str, Any]],
                              timeout: int, output_dir: Path, public_articles: list[dict[str, Any]],
                              *, account_id: str, submit=None, account: str | None = None) -> str:
    receipt = draft_submission_receipt(output_dir, public_articles, account_id=account_id, account=account)
    if receipt.get("status") == "accepted":
        return receipt["media_id"]
    if receipt.get("status") in {"add_in_flight", "add_outcome_unknown"}:
        media_id = recover_draft_after_ambiguous_add(session, access_token, articles, timeout)
        if not media_id:
            raise WeChatError("Previous draft/add outcome is unknown; refusing another submission")
        checkpoint_draft_submission(output_dir, public_articles, "accepted", account_id=account_id, account=account, media_id=media_id)
        return media_id
    checkpoint_draft_submission(output_dir, public_articles, "add_in_flight", account_id=account_id, account=account)
    try:
        media_id = (submit or add_draft)(session, access_token, articles, timeout)
        if not isinstance(media_id, str) or not media_id.strip():
            raise WeChatError("draft/add did not return a valid media_id")
    except Exception as exc:
        errcode = exc.errcode if isinstance(exc, WeChatError) else None
        checkpoint_draft_submission(output_dir, public_articles,
                                    "rejected" if errcode is not None else "add_outcome_unknown",
                                    account_id=account_id, account=account, errcode=errcode)
        raise
    checkpoint_draft_submission(output_dir, public_articles, "accepted", account_id=account_id, account=account, media_id=media_id)
    return media_id


def saved_draft_receipt(output_dir: Path, public_articles: list[dict[str, Any]],
                        *, account_id: str = "", account: str | None = None) -> dict[str, Any]:
    submission = draft_submission_receipt(output_dir, public_articles, account_id=account_id, account=account)
    summary_path = output_dir / "wechat_draft_summary.json"
    summary = read_json(summary_path)
    if summary_path.exists() and not isinstance(summary, dict):
        raise WeChatError(f"Cannot read existing draft receipt: {summary_path}")
    if not isinstance(summary, dict) or summary.get("dry_run"):
        return submission if submission.get("status") != "rejected" else {}
    key = draft_group_key(public_articles, account=account)
    if submission and submission.get("status") != "rejected":
        # Keep publish metadata only for the same accepted ID/source. A stale
        # summary's overwritten payload cannot replace the bound ledger ID.
        if submission.get("status") == "accepted":
            for draft in reversed(summary.get("drafts", [])):
                if (isinstance(draft, dict) and draft.get("media_id") == submission["media_id"]
                        and draft.get("group_key") == key and draft.get("account") == account):
                    return {**draft, **submission}
        return submission
    for draft in reversed(summary.get("drafts", [])):
        if not isinstance(draft, dict) or not draft.get("media_id") or draft.get("account") != account:
            continue
        saved_key = draft.get("group_key")
        if saved_key != key and draft.get("payload"):
            # Historical diagnostics use runner-absolute paths. Only read the
            # known local payload basename when restoring an artifact. Recompute
            # legacy identities that included generated photo credits as prose.
            payload = read_json(output_dir / Path(draft["payload"]).name)
            if isinstance(payload, dict) and isinstance(payload.get("articles"), list) and all(isinstance(item, dict) for item in payload["articles"]):
                saved_key = draft_group_key(payload["articles"], account=account)
        if saved_key == key:
            return dict(draft)
    return submission if submission.get("status") != "rejected" else {}


def saved_draft_prefix_length(output_dir: Path, public_articles: list[dict[str, Any]],
                             *, account_id: str = "", account: str | None = None) -> int:
    """Resume an accepted child group before retrying a previously split batch."""
    for length in range(len(public_articles) - 1, 0, -1):
        if saved_draft_receipt(output_dir, public_articles[:length], account_id=account_id, account=account):
            return length
    return 0


def checkpoint_wechat_drafts(output_dir: Path, drafts: list[dict[str, Any]], *, dry_run: bool) -> None:
    """Persist accepted IDs before verification/publish or any later failure."""
    path = output_dir / "wechat_draft_summary.json"
    previous = read_json(path)
    previous = previous if isinstance(previous, dict) and previous.get("dry_run", False) == dry_run else {}
    by_id = {
        (item.get("account"), str(item["media_id"])): item
        for item in previous.get("drafts", [])
        if isinstance(item, dict) and item.get("media_id")
    }
    by_id.update({(item.get("account"), str(item["media_id"])): item for item in drafts})
    all_drafts = list(by_id.values())
    summary = {
        **previous,
        "date_folder": output_dir.name,
        "dry_run": dry_run,
        "status": "verification_failed" if any(item.get("status") == "verification_failed" for item in all_drafts) else "in_progress",
        "draft_count": len(all_drafts),
        "drafts": all_drafts,
    }
    temporary = path.with_suffix(".json.tmp")
    write_json(temporary, summary)
    temporary.replace(path)


def submit_publish(session: requests.Session, access_token: str, media_id: str, timeout: int) -> str:
    response = post_wechat_json(
        session,
        f"https://api.weixin.qq.com/cgi-bin/freepublish/submit?access_token={access_token}",
        {"media_id": media_id},
        timeout,
        max_attempts=WECHAT_REQUEST_MAX_ATTEMPTS,
    )
    data = parse_wechat_json(response, "freepublish/submit")
    publish_id = data.get("publish_id")
    if not publish_id:
        raise WeChatError(f"freepublish/submit did not return publish_id: {data}")
    return str(publish_id)


def fake_image_url(report_dir: Path, token: str) -> str:
    safe = quote(f"{report_dir.name}-{token}", safe="")
    return f"https://example.com/wechat-dry-run/{safe}.jpg"


def fake_static_image_url(path: str) -> str:
    safe = quote(path or "trailing-image", safe="")
    return f"https://example.com/wechat-dry-run/static/{safe}"


def has_flash_reading(directory: Path) -> bool:
    from wechat_flash_receipt import is_flash_edition
    if is_flash_edition(directory):
        return True
    return is_flash_edition(directory, read_json(directory / "translation_status.json"))


def flash_title_metadata(directory, markdown, status, source_report, institution):
    from wechat_flash_draft import draft_title, guard_reason, headline
    original_headline = headline(markdown)
    title = draft_title(markdown)
    original_title = clean_source_report_name(status.get("source_title")) or source_report
    row = {"report_dir": str(directory), "wechat_markdown": str(directory / "wechat_article.md"),
           "title": title, "raw_title": original_headline, "header_title": original_headline, "wechat_title": title,
           "original_title": original_title, "source_report_name": source_report, "institution_name": institution,
           "title_decision": {"selection_reason": "flash_single_pass", "selected_title": title}}
    if reason := guard_reason(directory, markdown):
        row["wechat_flash_guard_reason"] = reason
    row["sensitive_title_reasons"] = nomura_sensitive_wechat_report_reasons(row, markdown)
    return row


def flash_guard_skip_record(metadata):
    reason = metadata.get("wechat_flash_guard_reason")
    if reason:
        return {**metadata, "skip_reason": reason, "hard_block_reason": reason,
                "matched_title": metadata["wechat_title"], "matched_title_field": "wechat_flash_guard"}
    return None


def build_flash_article(report_dir, index, args, session, token, output_dir, footer_url, mid_url,
                        markdown, status, metadata):
    from wechat_flash_draft import MID_ALT, bound_reading, render
    if metadata.get("wechat_flash_guard_reason"):
        raise ValueError(metadata["wechat_flash_guard_reason"])
    if not footer_url or not mid_url:
        raise ValueError("Both WeChat community cards are required for a Flash reading")
    selected = bound_reading(report_dir, markdown)
    title = metadata["wechat_title"]
    source_name = metadata["source_report_name"]
    volunteer = translation_volunteer_for_article(metadata["institution_name"], source_name or report_dir.name)
    pictures = {"mid": image_html(mid_url, MID_ALT), "footer": image_html(footer_url, "KC桌面")}
    images = []
    for n, (ref, path, digest) in enumerate(selected, 1):
        upload = path
        if args.dry_run:
            url = fake_image_url(report_dir, ref)
        else:
            if path.suffix.lower() not in {".jpg", ".jpeg", ".png"} or path.stat().st_size >= WECHAT_UPLOADIMG_MAX_BYTES:
                upload = prepare_article_upload_image(path, output_dir, f"article_{index:02d}_original_{n}")
            url = upload_article_image(session, token, upload, args.timeout)
            pacing_sleep("After uploading an original exhibit", args.image_upload_delay_seconds, False)
        pictures[ref] = image_html(url, f"研报原图 {n}")
        images.append({"token": ref, "path": str(upload), "url": url, "source_sha256": digest, "source": "source_report"})
    content = render(markdown, len(selected), pictures, brand_header_html(args.brand, metadata["header_title"]),
                     footer_html(args.disclaimer, volunteer), source_name, after_image_note_html(DEFAULT_AFTER_IMAGE_NOTE),
                     max_chars=args.max_content_chars, max_bytes=args.max_content_bytes)
    src = selected[0][1] if selected else choose_cover_image(report_dir, {}, output_dir / "_assets",
                                                              title=title, timeout=args.timeout)
    cover = prepare_cover_upload_image(src, output_dir, f"article_{index:02d}")
    thumb = f"DRY_RUN_THUMB_{index:02d}" if args.dry_run else upload_cover_material(session, token, cover, args.timeout)
    pacing_sleep("After uploading Flash cover", args.image_upload_delay_seconds, args.dry_run)
    digest = digest_from_markdown(markdown)
    article = {"article_type": "news", "title": title, "author": truncate_utf8_bytes(args.author, WECHAT_AUTHOR_MAX_BYTES),
               "digest": digest, "content": content, "thumb_media_id": thumb, "need_open_comment": 0,
               "only_fans_can_comment": 0, "pic_crop_235_1": WECHAT_COVER_CROP_235_1, "pic_crop_1_1": WECHAT_COVER_CROP_1_1}
    if args.content_source_url:
        article["content_source_url"] = args.content_source_url
    return {**metadata, "article": article, "digest": digest, "source_metadata": report_source_metadata(status),
            "translated_markdown": str(report_dir / "translated.md"), "translator_name": volunteer,
            "cover_image": str(cover), "inline_images": images, "content_chars": len(content),
            "content_bytes": utf8_byte_count(content), "visible_text_chars": len(visible_wechat_content_text(content)),
            "body_image_count": len(selected), "ai_image_count": 0, "source_image_count": len(selected),
            "source_image_sha256": [digest for _, _, digest in selected]}


def translated_article_title_metadata(
    report_dir: Path,
    markdown: str | None = None,
    status: dict[str, Any] | list[Any] | None = None,
) -> dict[str, Any]:
    if status is None:
        status = read_json(report_dir / "translation_status.json")
    data = status if isinstance(status, dict) else {}
    if jefferies_report_reason(report_dir, data, markdown):
        source_name = source_report_name_from_translated_dir(report_dir, data)
        return {"report_dir": str(report_dir), "source_report_name": source_name, "title": source_name,
                "wechat_title": source_name, "institution_name": data.get("institution_name") or infer_institution_name(source_name),
                "wechat_skip_reason": JEFFERIES_SKIP}
    if is_nomura_fixing_translation(data):
        title = data["source_title"]
        return {"report_dir": str(report_dir), "source_report_name": title, "original_title": title,
                "title": title, "wechat_title": title, "institution_name": data.get("institution_name") or ""}
    if has_flash_reading(report_dir):
        # A verifier may supply its legacy sanitized rendering. For this edition
        # the actual source/translation/article binding names the delivered copy.
        article = translated_wechat_markdown(report_dir, status)
        return flash_title_metadata(report_dir, article, data, source_report_name_from_translated_dir(report_dir, data),
                                    infer_institution_name(report_dir.name, data, article[:1200]))
    if markdown is None:
        markdown = translated_wechat_markdown(report_dir, status)
    fallback_title = report_dir.name
    if isinstance(status, dict):
        fallback_title = str(status.get("title") or fallback_title)
    institution_name = infer_institution_name(report_dir.name, status, markdown[:1200])
    source_report_name = source_report_name_from_translated_dir(report_dir, status)
    original_title = source_report_name
    if isinstance(status, dict):
        for key in ("source_title", "source_report_original_name", "original_report_name", "source_pdf"):
            candidate = clean_source_report_name(status.get(key))
            if candidate:
                original_title = candidate
                break
    raw_title = title_from_markdown(markdown, fallback_title)
    # A saved, complete generated title belongs to this article only while it
    # still matches its first heading. Combining that heading with a subtitle
    # can otherwise turn a valid short title into a clipped 35-character clause.
    # A later manual heading edit must continue to take precedence.
    decision = status.get("wechat_title_decision", {}) if isinstance(status, dict) else {}
    selected_title = str(decision.get("selected_title") or "") if isinstance(decision, dict) else ""
    first_heading = next((strip_markdown_markup(line.strip()) for line in markdown.splitlines()
                          if line.strip().startswith("#") and not APPENDIX_RE.match(line.strip())), "")
    selected_title = normalize_space(selected_title)
    heading_title = ensure_title_has_institution(first_heading, institution_name) if first_heading else ""
    title_input = raw_title
    if (selected_title and selected_title == normalize_space(heading_title)
            and len(selected_title) <= WECHAT_TITLE_MAX_CHARS
            and not title_quality_issues(selected_title, institution_name, source_report_name)):
        title_input = selected_title
    title = sharpen_wechat_title(
        ensure_title_has_institution(title_input, institution_name),
        institution_name,
    )
    wechat_title = fit_wechat_title(title, institution_name)
    title_before_neutralization = wechat_title
    wechat_title, title_neutralization_changes = neutralize_wechat_title(
        wechat_title,
        institution_name,
    )
    wechat_title = fit_wechat_title(wechat_title, institution_name)
    final_title_issues = title_quality_issues(wechat_title, institution_name, source_report_name)
    initial_title_quality_issues = list(final_title_issues)
    if final_title_issues:
        failed_title = wechat_title
        decision = status.get("wechat_title_decision", {}) if isinstance(status, dict) else {}
        generated_title = str(decision.get("selected_title") or "") if isinstance(decision, dict) else ""
        fallback_candidates = [
            generated_title,
            evidence_title_fallback(markdown, source_report_name, institution_name, WECHAT_TITLE_MAX_CHARS),
        ]
        for fallback_candidate in fallback_candidates:
            if not fallback_candidate:
                continue
            repaired_title = fit_wechat_title(fallback_candidate, institution_name)
            repaired_title, repaired_neutralization_changes = neutralize_wechat_title(
                repaired_title,
                institution_name,
            )
            repaired_title = fit_wechat_title(repaired_title, institution_name)
            if not title_quality_issues(repaired_title, institution_name, source_report_name):
                wechat_title = repaired_title
                title_before_neutralization = failed_title
                title_neutralization_changes = list(dict.fromkeys([
                    *title_neutralization_changes,
                    *repaired_neutralization_changes,
                    f"quality_fallback:{','.join(initial_title_quality_issues)}",
                ]))
                final_title_issues = []
                break
    if final_title_issues:
        failed_title = wechat_title
        wechat_title, quality_fallback_changes = ensure_publishable_neutral_title(
            wechat_title,
            institution_name,
            source_report_name,
            WECHAT_TITLE_MAX_CHARS,
            evidence_text=markdown,
        )
        title_before_neutralization = failed_title
        title_neutralization_changes = list(dict.fromkeys([
            *title_neutralization_changes,
            *quality_fallback_changes,
        ]))
        final_title_issues = []
    raw_title_decision = status.get("wechat_title_decision", {}) if isinstance(status, dict) else {}
    title_decision = dict(raw_title_decision) if isinstance(raw_title_decision, dict) else {}
    if title_neutralization_changes:
        title_decision["pre_upload_neutralization_title"] = title_before_neutralization
        title_decision["neutralization_changes"] = list(dict.fromkeys([
            *(title_decision.get("neutralization_changes") or []),
            *title_neutralization_changes,
        ]))
        title_decision["selection_reason"] = "deterministic_neutralization"
        title_decision["selected_title"] = wechat_title

    raw_header_title = content_header_title(raw_title, wechat_title)
    neutral_header_title, header_neutralization_changes = ensure_publishable_neutral_title(
        raw_header_title,
        institution_name,
        source_report_name,
        WECHAT_TITLE_MAX_CHARS,
        evidence_text=markdown,
    )
    header_title = strip_title_institution_prefix(
        fit_wechat_title(neutral_header_title, institution_name)
    )
    if header_neutralization_changes:
        title_decision["header_pre_neutralization_title"] = raw_header_title
        title_decision["header_neutralization_changes"] = header_neutralization_changes
    metadata = {
        "report_dir": str(report_dir),
        "raw_title": raw_title,
        "title": title,
        "wechat_title": wechat_title,
        "header_title": header_title,
        "institution_name": institution_name,
        "source_report_name": source_report_name,
        "original_title": original_title,
        "title_decision": title_decision,
    }
    metadata["sensitive_title_reasons"] = nomura_sensitive_wechat_report_reasons(
        metadata,
        markdown,
    )
    return metadata


def hard_blocked_portal_title_record(metadata: dict[str, Any]) -> dict[str, Any] | None:
    """Return an auditable skip record for any original or final portal title."""
    if record := flash_guard_skip_record(metadata):
        return record
    if record := jefferies_skip_record(metadata):
        return record
    seen: set[str] = set()
    for field in (
        "raw_title",
        "original_title",
        "source_report_name",
        "wechat_title",
        "header_title",
    ):
        candidate = normalize_space(str(metadata.get(field) or ""))
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        reason = hard_blocked_wechat_title_reason(candidate)
        if not reason:
            continue
        record = dict(metadata)
        record.update({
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
            "skip_reason": reason,
            "hard_block_reason": reason,
            "matched_title": matched_title,
            "matched_title_field": "nomura_sensitive_policy",
        })
        return record
    return None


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
    status = read_json(report_dir / "translation_status.json")
    if has_flash_reading(report_dir):
        markdown = translated_wechat_markdown(report_dir, status)
        return build_flash_article(report_dir, index, args, session, access_token, output_dir,
                                   trailing_image_url, mid_image_url, markdown, status,
                                   translated_article_title_metadata(report_dir, markdown, status))
    markdown, stock_changes = sanitize_wechat_stock_language(
        translated_wechat_markdown(report_dir, status),
        strict_h1_wording=False,
    )
    if stock_changes:
        log(f"Sanitized stock wording for {report_dir.name}: {len(stock_changes)} change(s).")
    title_metadata = translated_article_title_metadata(report_dir, markdown, status)
    institution_name = title_metadata["institution_name"]
    source_report_name = title_metadata["source_report_name"]
    translator_name = translation_volunteer_for_article(institution_name, source_report_name or report_dir.name)
    raw_title = title_metadata["raw_title"]
    title = title_metadata["title"]
    wechat_title = title_metadata["wechat_title"]
    header_title = title_metadata["header_title"]
    title_decision = title_metadata["title_decision"]
    markdown, heading_neutralization_changes = neutralize_markdown_headings(markdown, wechat_title)
    if heading_neutralization_changes:
        title_decision["body_heading_neutralization_changes"] = heading_neutralization_changes
    figure_paths = load_figure_paths(report_dir)
    figure_records = read_json(report_dir / 'figure_manifest.json')
    figure_sources = {row.get('token'): row.get('source_kind', 'mineru') for row in figure_records
                      if isinstance(row, dict)} if isinstance(figure_records, list) else {}

    image_urls: dict[str, str] = {}
    uploaded_images: list[dict[str, str]] = []
    for token, path in select_source_figure_items(report_dir, figure_paths, markdown, args.max_inline_images):
        if args.dry_run:
            image_url = fake_image_url(report_dir, token)
            upload_path = path
        else:
            if session is None or access_token is None:
                raise RuntimeError("session and access_token are required outside dry-run")
            upload_path = prepare_article_upload_image(path, output_dir, f"article_{index:02d}_{token.strip('[]').lower()}")
            image_url = upload_article_image(session, access_token, upload_path, args.timeout)
            pacing_sleep(f"After uploading inline image {index}:{token}", args.image_upload_delay_seconds, args.dry_run)
        image_urls[token] = image_url
        uploaded_images.append({"token": token, "path": str(upload_path), "url": image_url,
                                "source": figure_sources.get(token, 'mineru'),
                                "source_sha256": hashlib.sha256(path.read_bytes()).hexdigest()})

    target_min_images = len(uploaded_images) if uploaded_images else min(args.min_inline_images, args.max_inline_images)
    ai_image_index = 1
    while len(uploaded_images) < target_min_images:
        ai_token = f"PORTAL_AI_IMAGE_{ai_image_index:03d}"
        metadata = {}
        if args.dry_run:
            image_url = fake_static_image_url(f"editorial/{report_dir.name}/{ai_token}.jpg")
            ai_path = ""
            status_name = "editorial_dry_run"
        else:
            if session is None or access_token is None:
                raise RuntimeError("session and access_token are required outside dry-run")
            ai_path_obj, _source_url, status_name, _reason = download_pollinations_image(
                session, "", output_dir / "_assets" / f"article_{index:02d}_{ai_token.lower()}.jpg",
                min(args.timeout, 15), title,
            )
            metadata = illustration_metadata(ai_path_obj)
            ai_path = str(ai_path_obj)
            image_url = upload_article_image(session, access_token, ai_path_obj, args.timeout)
            pacing_sleep(f"After uploading editorial image {index}:{ai_token}", args.image_upload_delay_seconds, args.dry_run)
        uploaded_images.append({**metadata, "token": ai_token, "path": ai_path, "url": image_url, "source": status_name})
        ai_image_index += 1

    cover_image = choose_cover_image(report_dir, figure_paths, output_dir / "_assets",
                                    [Path(item["path"]) for item in uploaded_images if item.get("path")],
                                    session=None if args.dry_run else session,
                                    title=wechat_title, timeout=args.timeout)
    cover_image = prepare_cover_upload_image(cover_image, output_dir, f"article_{index:02d}")
    if args.dry_run:
        thumb_media_id = f"DRY_RUN_THUMB_{index:02d}"
    else:
        if session is None or access_token is None:
            raise RuntimeError("session and access_token are required outside dry-run")
        thumb_media_id = upload_cover_material(session, access_token, cover_image, args.timeout)
        pacing_sleep(f"After uploading cover image {index}", args.image_upload_delay_seconds, args.dry_run)

    content, visible_text_chars, body_image_count, fitted_image_count = render_fitted_wechat_html(
        markdown,
        header_title,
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
        wechat_title,
        translator_name,
        complete_comments=bool(isinstance(status, dict) and status.get("wechat_edition_files")),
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
    digest = digest_from_article_text(markdown, raw_title, wechat_title, header_title)

    article: dict[str, Any] = {
        "article_type": "news",
        "title": wechat_title,
        "author": truncate_utf8_bytes(args.author, WECHAT_AUTHOR_MAX_BYTES),
        "digest": digest,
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
        "translated_markdown": str(report_dir / "translated.md"),
        "title": title,
        "wechat_title": wechat_title,
        "header_title": header_title,
        "digest": digest,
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
        "ai_image_count": sum(1 for item in uploaded_images if item.get("source") not in {"mineru", "ocr_original"}),
        "source_image_count": sum(1 for item in uploaded_images[:fitted_image_count]
                                  if item.get('source') in {'mineru', 'ocr_original'}),
        "source_image_sha256": [item['source_sha256'] for item in uploaded_images[:fitted_image_count]
                                if item.get('source') in {'mineru', 'ocr_original'}],
    }


def chunked(items: list[Any], size: int) -> list[list[Any]]:
    return [items[idx : idx + size] for idx in range(0, len(items), size)]


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def write_wechat_title_log(
    output_dir: Path,
    date_folder: str,
    source: str,
    articles: list[dict[str, Any]],
    skipped: list[dict[str, Any]] | None = None,
) -> Path:
    """Persist one compact, auditable title ledger beside each daily draft summary."""
    entries: list[dict[str, Any]] = []

    def append_entry(item: dict[str, Any], uploaded: bool) -> None:
        entries.append({
            "source_report_name": item.get("source_report_name", ""),
            "institution_name": item.get("institution_name", ""),
            "title_before_upload": item.get("raw_title") or item.get("title", ""),
            "final_wechat_title": item.get("wechat_title") or item.get("title", ""),
            "translator_name": item.get("translator_name", ""),
            "uploaded": uploaded,
            "skip_reason": item.get("skip_reason", ""),
            "hard_block_reason": item.get("hard_block_reason", ""),
            "sensitive_title_reasons": item.get("sensitive_title_reasons", []),
            "matched_title": item.get("matched_title", ""),
            "matched_title_field": item.get("matched_title_field", ""),
            "report_dir": item.get("report_dir", ""),
            "generation_decision": item.get("title_decision", {}),
        })

    for item in articles:
        append_entry(item, True)
    for item in skipped or []:
        append_entry(item, False)
    payload = {
        "schema_version": 1,
        "date_folder": date_folder,
        "source": source,
        "generated_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "article_count": len(entries),
        "uploaded_count": sum(1 for entry in entries if entry["uploaded"]),
        "skipped_count": sum(1 for entry in entries if not entry["uploaded"]),
        "articles": entries,
    }
    path = output_dir / "wechat_title_log.json"
    write_json(path, payload)
    summary_path = os.getenv("GITHUB_STEP_SUMMARY")
    if summary_path:
        lines = [
            f"## WeChat title log: {source} / {date_folder}",
            "",
            "| Source report | Final title | Decision |",
            "|---|---|---|",
        ]
        for entry in entries:
            decision = entry.get("generation_decision") or {}
            report_name = str(entry["source_report_name"]).replace("|", "\\|")[:90]
            final_title = str(entry["final_wechat_title"]).replace("|", "\\|")
            reason = str(entry.get("skip_reason") or decision.get("selection_reason") or "upload_cleanup")
            lines.append(f"| {report_name} | {final_title} | {reason} |")
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write("\n".join(lines) + "\n")
    log(f"Wrote title log: {path}")
    return path


def is_article_size_error(exc: WeChatError) -> bool:
    return exc.errcode == 45008 or "article size out of limit" in str(exc).lower()


def is_cover_crop_error(exc: WeChatError) -> bool:
    text = str(exc).lower()
    return (
        exc.errcode in {53401, 53402}
        or "crop" in text
        or "cover" in text
        or "封面" in exc.errmsg
        or "裁剪" in exc.errmsg
        or "尺寸" in exc.errmsg
    )


def replacement_cover_media_id(
    session: requests.Session,
    access_token: str,
    output_dir: Path,
    draft_index: int,
    timeout: int,
) -> str:
    from free_editorial_images import bundled_fallback_image
    fallback, _metadata = bundled_fallback_image(output_dir / "_assets" / f"draft_{draft_index:02d}_replacement_cover.jpg", str(draft_index))
    return upload_cover_material(session, access_token, fallback, timeout)


def clear_cover_crop_fields(articles: list[dict[str, Any]]) -> None:
    for article in articles:
        article.pop("pic_crop_235_1", None)
        article.pop("pic_crop_1_1", None)


def normalize_group_cover_media(session: requests.Session, access_token: str,
                               group: list[dict[str, Any]], articles: list[dict[str, Any]],
                               output_dir: Path, draft_index: int, timeout: int) -> None:
    """Preserve each article's artwork when a cover upload needs a safer crop."""
    if len(group) != len(articles):
        raise WeChatError("Cover recovery article count mismatch")
    for index, (item, article) in enumerate(zip(group, articles), 1):
        source = Path(item.get("cover_image") or "")
        if not is_article_image_candidate(source):
            from free_editorial_images import bundled_fallback_image
            source, _metadata = bundled_fallback_image(output_dir / "_assets" / f"draft_{draft_index:02d}_{index:02d}_recovery.jpg", str(article.get("title") or ""), index=index)
        target = output_dir / "_assets" / f"draft_{draft_index:02d}_{index:02d}_safe_cover.jpg"
        save_wechat_cover_jpeg(source, target, WECHAT_SAFE_COVER_WIDTH, WECHAT_SAFE_COVER_HEIGHT)
        article["thumb_media_id"] = upload_cover_material(session, access_token, target, timeout)
        item["cover_image"] = str(target)
    clear_cover_crop_fields(articles)


def sync_article_media_fields(public_articles: list[dict[str, Any]], articles: list[dict[str, Any]]) -> None:
    """Persist the final cover fields without copying private runtime URLs."""
    for public, actual in zip(public_articles, articles):
        for key in ("thumb_media_id", "pic_crop_235_1", "pic_crop_1_1"):
            if key in actual:
                public[key] = actual[key]
            else:
                public.pop(key, None)


def article_payload(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    articles = [dict(item["article"]) for item in items]
    for article in articles:
        validate_wechat_reader_copy(article["title"], article.get("digest", ""), article["content"])
    return articles


def private_site_host(site_url: str) -> str:
    """Validate a deployment-only URL and return only its display hostname."""
    value = str(site_url or "").strip()
    if not value:
        return ""
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("--site-url must be an origin-only https URL")
    if parsed.port not in {None, 443}:
        raise ValueError("--site-url must use the default https port")
    return parsed.hostname.lower().rstrip(".")


def materialize_private_article_payload(
    articles: list[dict[str, Any]],
    site_url: str,
) -> list[dict[str, Any]]:
    """Materialize deployment-only values in the in-memory WeChat request."""
    host = private_site_host(site_url)
    rendered: list[dict[str, Any]] = []
    for raw_article in articles:
        article = dict(raw_article)
        article["content"] = re.sub(
            r"portal\.example\.(?:invalid|com)",
            PUBLIC_SITE_HOST,
            str(article.get("content") or ""),
            flags=re.I,
        )
        if host:
            source_url = str(article.get("content_source_url") or "")
            if source_url:
                article["content_source_url"] = source_url.replace(PUBLIC_SITE_HOST_PLACEHOLDER, host)
        rendered.append(article)
    return rendered


@dataclass(frozen=True)
class DraftDestination:
    account: str | None
    appid: str
    token: str | None
    trailing_image_url: str
    mid_image_url: str = ""

    def image_args(self) -> tuple[str, ...]:
        return (self.trailing_image_url, self.mid_image_url) if self.mid_image_url else (self.trailing_image_url,)

    def receipt_fields(self, group: list[dict[str, Any]]) -> dict[str, Any]:
        if self.account is None:
            return {}
        return {"account": self.account, "report_dirs": [item["report_dir"] for item in group]}


def prepare_draft_destinations(args, date_dir: Path, selected: list[Path], session: requests.Session | None,
                               *, fetch_token, resolve_asset, upload_image, planned_routes=None):
    """Resolve tokens and trailing image URLs before building account-bound payloads."""
    if planned_routes is None:
        routes, credentials = plan_destinations(args, date_dir, selected)
    else:
        if set(planned_routes) != set(selected) or any(account not in {*ACCOUNT_NAMES, None} for account in planned_routes.values()):
            raise ValueError("Invalid fixed WeChat destination plan")
        routes = dict(planned_routes)
        primary = (args.wechat_appid, args.wechat_secret)
        credentials = {None: primary}
        if any(account is not None for account in routes.values()):
            credentials.update(dict.fromkeys(ACCOUNT_NAMES, ("", "")) if args.dry_run else all_account_credentials(primary))
    if not selected:
        return routes, {}, None
    trailing_path = resolve_asset(args.trailing_image)
    if args.trailing_image and not trailing_path:
        raise RuntimeError(f"Trailing image not found: {args.trailing_image}")

    flash_accounts = {routes[report] for report in selected if has_flash_reading(report)}
    mid_path = resolve_asset(MID_IMAGE_PATH) if flash_accounts else None
    if flash_accounts and (not mid_path or not trailing_path):
        raise RuntimeError("Required Flash reading cards were not materialized")
    tokens = {}
    for account in dict.fromkeys(routes.values()):
        appid, secret = credentials[account]
        try:
            tokens[account] = fetch_token(session, appid, secret, args.timeout) if session is not None else None
        except WeChatError as exc:
            if account is None:
                raise
            raise WeChatError(f"WeChat token unavailable for {ACCOUNT_NAMES[account]} (errcode={exc.errcode})",
                              errcode=exc.errcode) from None

    destinations = {}
    for account, token in tokens.items():
        trailing_url = ""
        if trailing_path:
            if session is None:
                trailing_url = fake_static_image_url(str(trailing_path))
            else:
                trailing_url = upload_image(session, token, trailing_path, args.timeout)
                pacing_sleep("After uploading trailing image", args.image_upload_delay_seconds, args.dry_run)
        mid_url = ""
        if account in flash_accounts:
            mid_url = (fake_static_image_url(str(mid_path)) if session is None
                       else upload_image(session, token, mid_path, args.timeout))
            pacing_sleep("After uploading the middle card", args.image_upload_delay_seconds, args.dry_run)
        destinations[account] = DraftDestination(account, credentials[account][0], token, trailing_url, mid_url)
    return routes, destinations, trailing_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Create WeChat Official Account drafts from Portal translated reports.")
    parser.add_argument("--translated-root", default="portal_translated_reports")
    parser.add_argument("--date-folder", default="latest")
    parser.add_argument("--output-root", default="wechat_drafts")
    parser.add_argument("--max-articles", default="10")
    parser.add_argument("--article-offset", type=int, default=0)
    parser.add_argument("--include-institutions", default="", help="Comma list of institution keys/names to upload, e.g. bis,imf.")
    parser.add_argument("--articles-per-draft", type=int, default=DEFAULT_ARTICLES_PER_DRAFT)
    parser.add_argument("--max-inline-images", type=int, default=DEFAULT_MIN_INLINE_IMAGES)
    parser.add_argument("--min-inline-images", type=int, default=DEFAULT_MIN_INLINE_IMAGES)
    parser.add_argument("--max-body-chars", type=int, default=DEFAULT_BODY_VISIBLE_CHARS)
    parser.add_argument("--max-content-chars", type=int, default=DEFAULT_MAX_CONTENT_CHARS)
    parser.add_argument("--max-content-bytes", type=int, default=DEFAULT_MAX_CONTENT_BYTES)
    parser.add_argument("--brand", default=BRAND)
    parser.add_argument("--author", default=AUTHOR)
    parser.add_argument("--disclaimer", default=BOTTOM_DISCLAIMER)
    parser.add_argument("--body-hook", default=DEFAULT_BODY_HOOK)
    parser.add_argument("--trailing-image", default=DEFAULT_TRAILING_IMAGE)
    parser.add_argument("--content-source-url", default="")
    parser.add_argument("--site-url", default=os.getenv("PORTAL_SITE_URL", ""), help=argparse.SUPPRESS)
    parser.add_argument("--image-upload-delay-seconds", type=float, default=DEFAULT_WECHAT_IMAGE_UPLOAD_DELAY_SECONDS)
    parser.add_argument("--article-delay-seconds", type=float, default=DEFAULT_WECHAT_ARTICLE_DELAY_SECONDS)
    parser.add_argument("--draft-delay-seconds", type=float, default=DEFAULT_WECHAT_DRAFT_DELAY_SECONDS)
    parser.add_argument("--draft-verify-delay-seconds", type=float, default=DEFAULT_WECHAT_DRAFT_VERIFY_DELAY_SECONDS)
    parser.add_argument("--wechat-appid", default=os.getenv("WECHAT_MP_APPID", ""))
    parser.add_argument("--wechat-secret", default=os.getenv("WECHAT_MP_APPSECRET", ""))
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--publish", action="store_true", help="Submit each created draft for publishing.")
    parser.add_argument("--dry-run", action="store_true", help="Build payloads without calling WeChat APIs.")
    args = parser.parse_args()

    max_articles = parse_selection_limit(args.max_articles, "--max-articles")
    if args.article_offset < 0:
        raise ValueError("--article-offset must be non-negative")
    if not 1 <= args.articles_per_draft <= 9:
        raise ValueError("--articles-per-draft must be between 1 and 9")
    if args.max_inline_images < 0:
        raise ValueError("--max-inline-images must be non-negative")
    if args.min_inline_images < 0:
        raise ValueError("--min-inline-images must be non-negative")
    if args.max_body_chars < 200:
        raise ValueError("--max-body-chars must be at least 200")
    for attr in [
        "image_upload_delay_seconds",
        "article_delay_seconds",
        "draft_delay_seconds",
        "draft_verify_delay_seconds",
    ]:
        if getattr(args, attr) < 0:
            raise ValueError(f"--{attr.replace('_', '-')} must be non-negative")
    if args.site_url:
        private_site_host(args.site_url)
    if not args.dry_run and (not args.wechat_appid or not args.wechat_secret):
        raise ValueError("WECHAT_MP_APPID and WECHAT_MP_APPSECRET are required unless --dry-run is set")
    if not args.dry_run and not args.site_url:
        raise ValueError("PORTAL_SITE_URL is required unless --dry-run is set")

    root = Path(args.translated_root)
    date_dir = latest_date_dir(root) if args.date_folder == "latest" else root / args.date_folder
    if not date_dir.exists():
        raise RuntimeError(f"Date folder not found: {date_dir}")

    output_dir = Path(args.output_root) / date_dir.name
    output_dir.mkdir(parents=True, exist_ok=True)
    report_dirs = find_report_dirs(date_dir)
    if not report_dirs:
        translation_summary = read_json(date_dir / "translation_summary.json")
        if not legacy_all_reports_skipped_by_translation_title_guard(translation_summary):
            raise RuntimeError(f"No translated reports found under {date_dir}")
        summary_path = output_dir / "wechat_draft_summary.json"
        title_log_path = write_wechat_title_log(output_dir, date_dir.name, str(root), [], [])
        summary = {
            "date_folder": date_dir.name,
            "dry_run": args.dry_run,
            "publish": args.publish,
            "selected_count": 0,
            "draft_count": 0,
            "status": "skipped_legacy_translation_title_guard",
            "message": "This historical run predates title neutralization and contains no translated reports.",
            "title_log": str(title_log_path),
            "drafts": [],
            "articles": [],
        }
        write_json(summary_path, summary)
        log(f"Historical run has no translated reports after its legacy title guard; wrote summary: {summary_path}")
        return 0

    included_institutions = parse_institution_filter(args.include_institutions)
    institution_filtered_count = 0
    if included_institutions:
        filtered_report_dirs: list[Path] = []
        for report_dir in report_dirs:
            metadata = translated_article_title_metadata(report_dir)
            if metadata["institution_name"] in included_institutions:
                filtered_report_dirs.append(report_dir)
            else:
                institution_filtered_count += 1
        report_dirs = filtered_report_dirs

    if max_articles is None:
        selected = report_dirs[args.article_offset :]
    else:
        selected = report_dirs[args.article_offset : args.article_offset + max_articles]
    if not selected:
        raise RuntimeError(f"No translated reports selected from {date_dir}")

    input_selected_count = len(selected)
    skipped_title_policy: list[dict[str, Any]] = []
    allowed_selected: list[Path] = []
    for report_dir in selected:
        metadata = translated_article_title_metadata(report_dir)
        blocked_record = hard_blocked_portal_title_record(metadata)
        if blocked_record:
            skipped_title_policy.append(blocked_record)
            log(
                "Skipped WeChat article before image/draft upload: "
                f"{blocked_record['matched_title']} "
                f"({blocked_record['skip_reason']}, field={blocked_record['matched_title_field']})"
            )
            continue
        allowed_selected.append(report_dir)
        neutralization_changes = (metadata.get("title_decision") or {}).get("neutralization_changes") or []
        if neutralization_changes:
            log(
                "Kept WeChat article after deterministic title neutralization: "
                f"{metadata['wechat_title']} ({', '.join(neutralization_changes)})"
            )
    selected = allowed_selected

    log(
        f"Selected {len(selected)} translated reports from {date_dir} "
        f"(institution_filtered={institution_filtered_count}; "
        f"hard_blocked={len(skipped_title_policy)}; "
        "other title issues are rewritten without reducing article count)"
    )

    session = requests.Session() if selected and not args.dry_run else None
    routes, destinations, trailing_image_path = prepare_draft_destinations(
        args, date_dir, selected, session, fetch_token=get_stable_access_token,
        resolve_asset=resolve_repo_asset_path, upload_image=upload_article_image,
    )

    built_articles = []
    for idx, report_dir in enumerate(selected, 1):
        start_time = time.monotonic()
        log(f"Building WeChat article {idx}/{len(selected)}: {report_dir.name}")
        target = destinations[routes[report_dir]]
        article_item = build_article(report_dir, idx, args, session, target.token, output_dir, *target.image_args())
        if target.account is not None:
            article_item["account"] = target.account
        built_articles.append(article_item)
        log(
            f"Built WeChat article {idx}/{len(selected)} in {time.monotonic() - start_time:.1f}s: "
            f"{article_item['wechat_title']} "
            f"(body_images={article_item['body_image_count']}, ai_images={article_item['ai_image_count']})"
        )
        if idx < len(selected):
            pacing_sleep(f"After building WeChat article {idx}/{len(selected)}", args.article_delay_seconds, args.dry_run)

    drafts = []
    publication_day = (wechat_publication_date(date_dir.name, os.getenv("WECHAT_ROUTING_SCOPE"))
                       if any(routes.values()) else None)
    group_sizes = account_group_sizes(selected, routes, output_dir, args.articles_per_draft, publication_day)

    def create_draft(group: list[dict[str, Any]], target: DraftDestination) -> None:
        access_token = target.token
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
                try:
                    log(f"Creating WeChat draft {draft_index}")
                    pacing_sleep(f"Before creating WeChat draft {draft_index}", args.draft_delay_seconds, args.dry_run)
                    media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                         public_articles, account_id=target.appid, account=target.account, submit=add_draft)
                except WeChatError as exc:
                    if is_cover_crop_error(exc):
                        log("WeChat rejected explicit cover crop fields; keeping each cover and retrying without those fields.")
                        clear_cover_crop_fields(articles)
                        pacing_sleep(f"Before retrying WeChat draft {draft_index}", args.draft_delay_seconds, args.dry_run)
                        try:
                            media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                                 public_articles, account_id=target.appid, account=target.account, submit=add_draft)
                        except WeChatError as retry_exc:
                            if not is_cover_crop_error(retry_exc):
                                raise
                            log("Normalizing each article's existing cover for one final crop recovery attempt.")
                            normalize_group_cover_media(session, access_token, group, articles, output_dir, draft_index, args.timeout)
                            pacing_sleep(f"Before retrying WeChat draft {draft_index} with normalized covers", args.draft_delay_seconds, args.dry_run)
                            media_id = add_draft_with_checkpoint(session, access_token, articles, args.timeout, output_dir,
                                                                 public_articles, account_id=target.appid, account=target.account, submit=add_draft)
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
        # Persist only the public template. The deployment hostname exists
        # solely in the in-memory request sent to WeChat.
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

    groups_by_account = {account: [] for account in destinations}
    for article in built_articles:
        groups_by_account[article.get("account")].append(article)
    for account, articles in groups_by_account.items():
        offset = 0
        for size in group_sizes[account]:
            create_draft(articles[offset:offset + size], destinations[account])
            offset += size

    title_log_path = write_wechat_title_log(
        output_dir,
        date_dir.name,
        str(root),
        built_articles,
        skipped_title_policy,
    )
    summary = {
        "date_folder": date_dir.name,
        "dry_run": args.dry_run,
        "publish": args.publish,
        "max_articles": "all" if max_articles is None else max_articles,
        "input_selected_count": input_selected_count,
        "selected_count": len(selected),
        "include_institutions": sorted(included_institutions),
        "institution_filtered_count": institution_filtered_count,
        "skipped_title_policy_count": len(skipped_title_policy),
        "skipped_title_policy": skipped_title_policy,
        "articles_per_draft": args.articles_per_draft,
        "draft_count": len(drafts),
        "max_body_chars": args.max_body_chars,
        "max_content_chars": args.max_content_chars,
        "max_content_bytes": args.max_content_bytes,
        "min_inline_images": args.min_inline_images,
        "max_inline_images": args.max_inline_images,
        "body_hook": args.body_hook,
        "image_upload_delay_seconds": args.image_upload_delay_seconds,
        "article_delay_seconds": args.article_delay_seconds,
        "draft_delay_seconds": args.draft_delay_seconds,
        "draft_verify_delay_seconds": args.draft_verify_delay_seconds,
        "trailing_image": str(trailing_image_path) if trailing_image_path else "",
        "title_log": str(title_log_path),
        "drafts": drafts,
        "articles": [
            {
                "title": item["title"],
                "wechat_title": item["wechat_title"],
                "header_title": item.get("header_title", ""),
                "digest": item.get("digest", ""),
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
                "ai_image_count": item["ai_image_count"],
                "source_image_count": item.get("source_image_count"),
                "source_image_sha256": item.get("source_image_sha256"),
                "cover_image": item["cover_image"],
            }
            for item in built_articles
        ],
    }
    summary["status"] = "dry_run" if args.dry_run else "verified"
    summary_path = output_dir / "wechat_draft_summary.json"
    write_json(summary_path, summary)
    log(f"Wrote summary: {summary_path}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
