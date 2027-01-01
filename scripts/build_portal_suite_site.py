#!/usr/bin/env python3
"""Build the static Portal Suite Pages artifact."""

from __future__ import annotations

from portal_report_visibility import member_only_report, public_catalog_projection, retired_report_ids, retirement_floor, retired_runtime_catalog
from portal_home_landing import INSTITUTION_HUBS, patch_institution_footer
from portal_lazy_assets import fingerprint_newsfeed_loader, fingerprint_reader_loaders
from portal_discovery_quality import (
    ISSUE_BINDING, ReportSourceIndex, editorial_topic_labels, original_report_names,
    repair_institution_prefix, research_entities, sentence_excerpt, title_quality_flags,
    discovery_title, site_aliases, public_cover_title, new_source_record, SOURCE_DETAILS_FROM, dated_reading_sentence,
)
from functools import lru_cache
from collections import Counter

import argparse
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
import gzip
import hashlib
from html import escape as html_escape, unescape as html_unescape
from html.parser import HTMLParser
import json
import math
import os
import re
import shutil
import tempfile
import unicodedata
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import quote, urlencode, urlsplit, urlunsplit


PUBLIC_ITEM_KEYS = [
    "id",
    "title",
    "title_zh",
    "cover_title",
    "filename",
    "date_folder",
    "date_folders",
    "published_at",
    "bank_code",
    "bank_name",
    "password_group",
    "size_bytes",
    "client_modified",
    "server_modified",
    "first_seen_at_bjt",
    "last_seen_at_bjt",
    "available",
    "industry",
    "sector",
    "category",
    "pdf_archived",
    "page_count",
    "first_page_width",
    "first_page_height",
    "first_page_orientation",
    "first_page_landscape",
]

RECOMMENDATION_ITEM_KEYS = [
    "id",
    "title",
    "title_zh",
    "date_folder",
    "bank_code",
    "bank_name",
    "size_bytes",
    "available",
    "industry",
    "sector",
    "category",
    "pdf_archived",
    "page_count",
]

BANK_ALIASES = [
    "goldman sachs",
    "j p morgan",
    "jp morgan",
    "jpmorgan",
    "morgan stanley",
    "deutsche bank",
    "bank of america",
    "bofa",
    "barclays",
    "bernstein",
    "jefferies",
    "nomura",
    "citi",
    "citigroup",
    "ubs",
    "hsbc",
    "gs",
    "jpm",
    "ms",
    "db",
    "barc",
    "jef",
    "nom",
]

SITE_BASE_URL = "https://portal.example.invalid"
SITEMAP_REPORT_CHUNK_SIZE = 5000
REPORT_INDEX_PAGE_SIZE = 200
BLOG_INDEX_PAGE_SIZE = 30
INDEXNOW_KEY = "b7c3e9a41d8f52e604a71bc93f2d6e80"
RSS_ITEM_LIMIT = 100
LLMS_REPORT_LIMIT = 200
LLMS_BLOG_LIMIT = 50
CATALOG_PREVIEW_LIMIT = 40
REPORT_DETAIL_SHARD_PREFIX_LENGTH = 2
BERNSTEIN_PAGE_PATH = "reports/institutions/bernstein/"
# Bump only when canonical SEO page templates materially change. This is a
# stable release revision, not the date on which a build happens to run.
SEO_PAGE_TEMPLATE_REVISION_DATE = "2026-09-23"
HUB_INDEX_PAGE_SIZE = 100
SEARCH_INDEX_SHARD_MAX_BYTES = 3 * 1024 * 1024
BLOG_START_DATE = "2026-07-27"
BLOG_PUBLIC_BRAND = "KC桌面"
BLOG_TITLE_SUFFIX = f" | {BLOG_PUBLIC_BRAND}"
PUBLIC_AGGREGATOR_PATTERN = re.compile(
    r"(?:report[\s._-]*ify(?:\.cn)?|nash[\s._-]*ai(?:\.cn)?|macro[\s._-]*gate|"
    r"support[\s._-]+contact|portal[\s._-]*(?:suite|alternate|娱乐)|kc[\s._-]+desk[\s._-]+notes|two[\s._-]*tigers|"
    r"hibor\.com\.cn|慧博)",
    re.IGNORECASE,
)
PUBLIC_CATALOG_TEXT_KEYS = {
    "title", "title_zh", "filename", "bank_code", "bank_name", "industry", "sector", "category",
}


def public_source_text(value: Any, fallback: str = "") -> str:
    """Remove aggregator and retired deployment names from public text."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(character for character in text if unicodedata.category(character) != "Cf")
    text = PUBLIC_AGGREGATOR_PATTERN.sub("", text)
    text = re.sub(r"\b(?:by|from)\b(?=\s*(?:$|[|·:/,_-]))", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^[\s|·:：/,_-]+|[\s|·:：/,_-]+$", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text or fallback


def public_brand_text(value: Any, fallback: str = "") -> str:
    """Canonicalize retired brand-position text to the public brand."""
    text = unicodedata.normalize("NFKC", str(value or ""))
    text = "".join(character for character in text if unicodedata.category(character) != "Cf")
    text = PUBLIC_AGGREGATOR_PATTERN.sub(BLOG_PUBLIC_BRAND, text)
    text = re.sub(rf"(?:{re.escape(BLOG_PUBLIC_BRAND)})(?:\s*[|·:：/\\-]\s*{re.escape(BLOG_PUBLIC_BRAND)})+", BLOG_PUBLIC_BRAND, text)
    text = re.sub(r"\s{2,}", " ", text).strip()
    return text or fallback


def public_catalog_item(item: dict[str, Any]) -> dict[str, Any]:
    result = {key: item.get(key) for key in PUBLIC_ITEM_KEYS if key in item}
    if "cover_title" in result:
        heading = public_source_text(public_cover_title(item))
        if heading:
            result["cover_title"] = heading
        else:
            result.pop("cover_title")
    for key in PUBLIC_CATALOG_TEXT_KEYS:
        if key in result:
            result[key] = public_source_text(result[key])
    if "title" in result:
        result["title"] = public_source_text(result["title"], "Untitled report")
    if "filename" in result:
        result["filename"] = public_source_text(result["filename"], "report.pdf")
    if result.get("title_zh"):
        result["title_zh"] = repair_institution_prefix(
            str(result.get("title") or ""), str(result["title_zh"]), INSTITUTION_HUBS,
        )
    if member_only_report(item) and not member_only_report(result):
        result["bank_code"] = "JEF"
    return result

# Mirrors every non-fallback category used by the browser. Together with the
# ``Other`` fallback these are the same 15 possible classifications. Chinese
# alternatives are deliberately outside the English word boundaries because
# ``\b`` does not segment CJK text usefully.
SEO_INDUSTRY_RULES = [
    (
        "Macro / FX / Rates",
        re.compile(
            r"(?:\b(macro|fx|foreign exchange|currency|cny|yuan|dollar|usd|rate|rates|yield|fed|ecb|boj|inflation|cpi|pmi|gdp|economy|economic|recession|treasury|bond|nominal|real rate)\b"
            r"|宏观|外汇|汇率|人民币|美元|利率|收益率|美联储|欧洲央行|日本央行|通胀|国债|债券|经济周期)",
            re.I,
        ),
    ),
    (
        "Equity Strategy",
        re.compile(
            r"(?:\b(strategy|equity strategy|market strategy|asset allocation|portfolio|index|earnings revision|valuation|eps|target price)\b"
            r"|权益策略|股票策略|市场策略|资产配置|投资组合|指数策略|盈利预测|估值|目标价)",
            re.I,
        ),
    ),
    (
        "Tech / AI / Semis",
        re.compile(
            r"(?:\b(ai|artificial intelligence|semiconductor|semis|chip|chips|memory|dram|nand|hbm|gpu|server|software|cloud|data center|datacenter|robot|robotics)\b"
            r"|人工智能|半导体|芯片|存储|服务器|软件|云计算|数据中心|机器人|信息科技|科技行业|科技硬件|科技板块)",
            re.I,
        ),
    ),
    (
        "Internet / Media",
        re.compile(
            r"(?:\b(internet|media|gaming|game|music|streaming|advertising|ecommerce|e-commerce|platform|social|takeaway|food delivery|new media)\b"
            r"|互联网|媒体|游戏|音乐|流媒体|广告|电商|电子商务|平台经济|社交|外卖)",
            re.I,
        ),
    ),
    (
        "Autos / EV / Batteries",
        re.compile(
            r"(?:\b(auto|autos|automotive|vehicle|ev|bev|battery|batteries|lithium|ess|adas|mobility|tesla|byd)\b"
            r"|汽车|电动车|电动汽车|新能源汽车|电池|锂电|储能|自动驾驶|出行)",
            re.I,
        ),
    ),
    (
        "Energy / Utilities",
        re.compile(
            r"(?:\b(energy|oil|gas|lng|solar|wind|power|utility|utilities|renewable|coal|electricity|grid)\b"
            r"|能源|石油|原油|天然气|液化天然气|光伏|风电|电力|公用事业|可再生能源|煤炭|电网)",
            re.I,
        ),
    ),
    (
        "Metals / Mining",
        re.compile(
            r"(?:\b(metal|metals|mining|copper|aluminum|aluminium|steel|iron ore|gold|silver|nickel|commodity|commodities)\b"
            r"|金属|矿业|采矿|铜|铝|钢铁|铁矿石|黄金|白银|镍|大宗商品)",
            re.I,
        ),
    ),
    (
        "Healthcare / Biotech",
        re.compile(
            r"(?:\b(healthcare|health care|biotech|pharma|pharmaceutical|drug|medical|hospital|medtech|vaccine|therapy)\b"
            r"|医疗|医药|生物科技|生物技术|制药|药品|医院|医疗器械|疫苗|疗法)",
            re.I,
        ),
    ),
    (
        "Consumer / Retail",
        re.compile(
            r"(?:\b(consumer|retail|apparel|luxury|brand|restaurant|food|beverage|travel retail|staples|discretionary)\b"
            r"|消费|零售|服装|奢侈品|品牌|餐饮|食品|饮料|旅游零售|必选消费|可选消费)",
            re.I,
        ),
    ),
    (
        "Banks / Financials",
        re.compile(
            r"(?:\b(bank|banks|banking|insurance|broker|brokerage|asset manager|fintech|exchange|financials|payment)\b"
            r"|银行|保险|券商|经纪|资产管理|金融科技|交易所|支付)",
            re.I,
        ),
    ),
    (
        "Real Estate",
        re.compile(
            r"(?:\b(real estate|property|housing|developer|reit|mortgage|homebuilder|construction)\b"
            r"|房地产|物业|住房|住宅|地产开发|房企|房托|按揭|房贷|建筑)",
            re.I,
        ),
    ),
    (
        "Industrials / Capex",
        re.compile(
            r"(?:\b(industrial|industrials|machinery|automation|capex|capital goods|aerospace|defense|rail|shipping|logistics|transport)\b"
            r"|工业|机械|自动化|资本开支|资本品|航空航天|国防|铁路|航运|物流|运输)",
            re.I,
        ),
    ),
    (
        "Policy / Geopolitics",
        re.compile(
            r"(?:\b(policy|politics|geopolitic|geopolitical|tariff|trade war|election|sanction|iran|russia|taiwan|strait|security)\b"
            r"|政策|政治|地缘政治|关税|贸易战|选举|制裁|台海|国家安全)",
            re.I,
        ),
    ),
    (
        "ESG / Climate",
        re.compile(
            r"(?:\b(esg|climate|carbon|decarbon|emission|sustainable|sustainability|green|transition)\b"
            r"|环境社会治理|气候|碳中和|碳排放|脱碳|排放|可持续|绿色转型)",
            re.I,
        ),
    ),
]

TOPIC_HUBS: tuple[dict[str, str], ...] = (
    {"label": "Macro / FX / Rates", "slug": "macro-fx-rates", "name_zh": "宏观、外汇与利率", "keywords": "宏观研报,外汇研报,利率研报,债券研究,macro research,FX research,rates research"},
    {"label": "Equity Strategy", "slug": "equity-strategy", "name_zh": "股票与权益策略", "keywords": "股票策略研报,权益策略,资产配置,估值研究,equity strategy"},
    {"label": "Tech / AI / Semis", "slug": "tech-ai-semis", "name_zh": "科技、人工智能与半导体", "keywords": "AI研报,人工智能研报,半导体研报,科技研报,semiconductor research"},
    {"label": "Internet / Media", "slug": "internet-media", "name_zh": "互联网与媒体", "keywords": "互联网研报,媒体研报,电商研究,游戏研究,internet research"},
    {"label": "Autos / EV / Batteries", "slug": "autos-ev-batteries", "name_zh": "汽车、电动车与电池", "keywords": "汽车研报,电动车研报,新能源汽车,电池研究,EV research"},
    {"label": "Energy / Utilities", "slug": "energy-utilities", "name_zh": "能源与公用事业", "keywords": "能源研报,原油研究,天然气研究,公用事业,energy research"},
    {"label": "Metals / Mining", "slug": "metals-mining", "name_zh": "金属与矿业", "keywords": "金属研报,矿业研报,铜研究,黄金研究,mining research"},
    {"label": "Healthcare / Biotech", "slug": "healthcare-biotech", "name_zh": "医疗健康与生物科技", "keywords": "医疗研报,医药研报,生物科技研报,healthcare research,biotech research"},
    {"label": "Consumer / Retail", "slug": "consumer-retail", "name_zh": "消费与零售", "keywords": "消费研报,零售研报,品牌研究,consumer research,retail research"},
    {"label": "Banks / Financials", "slug": "banks-financials", "name_zh": "银行与金融", "keywords": "银行研报,金融研报,保险研究,券商研究,financials research"},
    {"label": "Real Estate", "slug": "real-estate", "name_zh": "房地产", "keywords": "房地产研报,住房研究,物业研究,real estate research"},
    {"label": "Industrials / Capex", "slug": "industrials-capex", "name_zh": "工业与资本开支", "keywords": "工业研报,制造业研究,资本开支,industrials research,capex research"},
    {"label": "Policy / Geopolitics", "slug": "policy-geopolitics", "name_zh": "政策与地缘政治", "keywords": "政策研报,地缘政治,关税研究,geopolitics research,policy research"},
    {"label": "ESG / Climate", "slug": "esg-climate", "name_zh": "ESG与气候", "keywords": "ESG研报,气候研究,碳中和,可持续发展,climate research"},
)
# Keep the archive placeholder independent from SITE_BASE_URL. The deployment
# materializer replaces SITE_BASE_URL with the live origin before this module
# runs, while committed Blog archive HTML intentionally retains the neutral
# placeholder and still needs a runtime substitution.
PUBLIC_SITE_HOST_PLACEHOLDER = bytes(
    (112, 111, 114, 116, 97, 108, 46, 101, 120, 97, 109, 112, 108, 101, 46, 105, 110, 118, 97, 108, 105, 100)
).decode("ascii")
DEFAULT_SEARCH_INDEX_LIMIT_GIB = 0.09
BLOG_ARCHIVE_SCHEMA_VERSION = 1
BLOG_SOURCE_LABELS = {
    "xhs_notes": "外资研报",
    "institutions": "研究机构",
    "consulting": "咨询公司",
    "ark": "ARK Invest",
    "institutions_bis_repair": "研究机构",
    "root": "综合研报",
    "legacy": "历史稿件",
}
BLOG_SOURCE_ORDER = {name: index for index, name in enumerate(BLOG_SOURCE_LABELS)}
BLOG_SOURCE_PUBLICATION_DAY_OFFSETS = {"xhs_notes": 1, "root": 1}
BLOG_MAX_PAYLOAD_BYTES = 20 * 1024 * 1024
BLOG_MAX_ARTICLE_HTML_CHARS = 2_000_000
BLOG_ALLOWED_TAGS = {
    "a", "b", "blockquote", "br", "caption", "code", "div", "em", "figcaption",
    "figure", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "li",
    "ol", "p", "pre", "s", "section", "small", "span", "strong", "sub", "sup",
    "table", "tbody", "td", "tfoot", "th", "thead", "tr", "u", "ul",
}
BLOG_DROP_CONTENT_TAGS = {"embed", "iframe", "math", "object", "script", "style", "svg", "template"}
BLOG_VOID_TAGS = {"br", "hr", "img"}
BLOG_STYLE_PROPERTIES = {
    "background", "background-color", "border", "border-bottom", "border-bottom-color",
    "border-bottom-style", "border-bottom-width", "border-color", "border-left",
    "border-left-color", "border-left-style", "border-left-width", "border-radius",
    "border-right", "border-right-color", "border-right-style", "border-right-width",
    "border-style", "border-top", "border-top-color", "border-top-style", "border-top-width",
    "border-width", "box-sizing", "color", "display", "font-family", "font-size",
    "font-style", "font-weight", "height", "letter-spacing", "line-height", "list-style",
    "list-style-position", "list-style-type", "margin", "margin-bottom", "margin-left",
    "margin-right", "margin-top", "max-height", "max-width", "min-height", "min-width",
    "overflow-wrap", "padding", "padding-bottom", "padding-left", "padding-right",
    "padding-top", "text-align", "text-decoration", "vertical-align", "white-space", "width",
    "word-break",
}


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_json_default(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        return load_json(path)
    except (OSError, json.JSONDecodeError):
        return default


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_search_text(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).lower()
    chars: list[str] = []
    previous_space = True
    for char in text:
        category = unicodedata.category(char)
        if category[0] in {"L", "N"}:
            chars.append(char)
            previous_space = False
        elif not previous_space:
            chars.append(" ")
            previous_space = True
    return "".join(chars).strip()


def strip_leading_sequence(value: str) -> str:
    text = str(value or "")
    return re.sub(r"^(?:\d{1,4}[-_]){1,3}", "", text).strip()


def strip_extension(value: str) -> str:
    text = str(value or "").strip()
    if text.lower().endswith(".pdf"):
        return text[:-4]
    return text


def strip_trailing_date(value: str) -> str:
    return re.sub(r"[-_\s~]+(?:20)?\d{6,8}$", "", value).strip()


def compact_space(value: str) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def strip_leading_bank_alias(value: str) -> str:
    text = normalize_search_text(value)
    for alias in sorted(BANK_ALIASES, key=len, reverse=True):
        normalized_alias = normalize_search_text(alias)
        if text == normalized_alias:
            return ""
        prefix = f"{normalized_alias} "
        if text.startswith(prefix):
            return text[len(prefix):].strip()
    return text


def title_keys(value: str) -> set[str]:
    base = strip_extension(Path(str(value or "")).name)
    variants = {
        base,
        strip_leading_sequence(base),
    }
    variants |= {strip_trailing_date(item) for item in list(variants)}

    keys: set[str] = set()
    for variant in variants:
        normalized = normalize_search_text(variant)
        if normalized:
            keys.add(normalized)
            without_bank = strip_leading_bank_alias(normalized)
            if without_bank:
                keys.add(without_bank)
    return keys


def append_unique_text(target: list[str], value: str) -> None:
    text = normalize_search_text(public_source_text(value))
    if text and text not in target:
        target.append(text)


def build_title_lookup(items: list[dict[str, Any]]) -> dict[str, str]:
    lookup: dict[str, str] = {}
    collisions: set[str] = set()
    for item in items:
        report_id = str(item.get("id") or "")
        if not report_id:
            continue
        values = [
            str(item.get("title") or ""),
            str(item.get("filename") or ""),
        ]
        for value in values:
            for key in title_keys(value):
                if member_only_report(item):
                    key = "member-only/" + key
                existing = lookup.get(key)
                if existing and existing != report_id:
                    collisions.add(key)
                    continue
                lookup[key] = report_id
    for key in collisions:
        lookup.pop(key, None)
    return lookup


def match_report_id(value: str, lookup: dict[str, str], *, restricted: bool | None = None) -> str:
    # Normalized title keys discard bank prefixes; never cross the publication
    # boundary when deduplicating rows or attaching extracted full text.
    if restricted is None:
        restricted = bool(member_only_report({"title": value}))
    for key in title_keys(value):
        if restricted:
            key = "member-only/" + key
        report_id = lookup.get(key)
        if report_id:
            return report_id
    return ""


def iter_bank_catalog_titles(root: Path) -> list[tuple[str, str]]:
    if not root.exists():
        return []
    titles: list[tuple[str, str]] = []
    for path in sorted(root.glob("*/*.txt")):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            match = re.fullmatch(r"【(.+)】", stripped)
            if match:
                titles.append((match.group(1).strip(), str(path)))
    return titles


def trailing_date_from_title(value: str) -> str:
    text = strip_extension(str(value or "")).strip()
    match = re.search(r"[-_\s~]+(?:20)?(\d{6}|\d{8})$", text)
    if not match:
        return ""
    date = match.group(1)
    if len(date) == 8 and date.startswith("20"):
        return date[2:]
    return date


def source_date_from_path(source_path: str) -> str:
    for part in Path(source_path).parts:
        if re.fullmatch(r"\d{6}", part):
            return part
    return ""


def archive_item_id(title: str, bank_code: str) -> str:
    key = normalize_search_text(f"{bank_code} {strip_extension(title)}")
    return hashlib.sha256(f"portal-archive-title:{key}".encode("utf-8")).hexdigest()[:24]


def normalize_archive_item(item: dict[str, Any], updated_at_bjt: str) -> dict[str, Any]:
    title = str(item.get("title") or item.get("filename") or "").strip()
    filename = str(item.get("filename") or f"{title}.pdf").strip()
    bank_code = str(item.get("bank_code") or item.get("bank_name") or "Archive").strip() or "Archive"
    date_folder = str(item.get("date_folder") or trailing_date_from_title(title) or "").strip()
    date_folders = item.get("date_folders") if isinstance(item.get("date_folders"), list) else []
    date_folders = sorted({str(value) for value in date_folders if str(value or "").strip()}, key=sort_date_value)
    if date_folder and date_folder not in date_folders:
        date_folders.append(date_folder)
        date_folders = sorted(set(date_folders), key=sort_date_value)
    report_id = str(item.get("id") or archive_item_id(title, bank_code)).strip()
    return {
        "id": report_id,
        "title": title,
        "title_zh": str(item.get("title_zh") or "").strip(),
        "filename": filename,
        "date_folder": date_folder,
        "date_folders": date_folders,
        "bank_code": bank_code,
        "bank_name": str(item.get("bank_name") or bank_code).strip(),
        "password_group": str(item.get("password_group") or "default").strip(),
        "size_bytes": int(item.get("size_bytes") or 0),
        "first_seen_at_bjt": str(item.get("first_seen_at_bjt") or updated_at_bjt or "").strip(),
        "last_seen_at_bjt": str(item.get("last_seen_at_bjt") or updated_at_bjt or "").strip(),
        "available": False,
        "present_in_latest_scan": False,
        "industry": str(item.get("industry") or "").strip(),
        "sector": str(item.get("sector") or "").strip(),
        "category": str(item.get("category") or "").strip(),
        "pdf_archived": True,
        "pdf_archived_at_bjt": str(item.get("pdf_archived_at_bjt") or updated_at_bjt or "").strip(),
        "archive_reason": str(item.get("archive_reason") or "text_only_archive").strip(),
        "page_count": item.get("page_count") or None,
    }


def archive_sort_key(item: dict[str, Any]) -> tuple[int, int, str, str]:
    rank, date_num, date_text = sort_date_value(str(item.get("date_folder") or ""))
    valid_rank = 0 if rank == 0 else 1
    return (valid_rank, -date_num, date_text, normalize_search_text(str(item.get("title") or "")))


def build_archive_catalog(
    live_catalog: dict[str, Any],
    previous_archive: dict[str, Any],
    bank_catalog_root: Path,
) -> dict[str, Any]:
    updated_at_bjt = str(live_catalog.get("updated_at_bjt") or "")
    live_items = [item for item in live_catalog.get("items", []) if item.get("id")]
    live_lookup = build_title_lookup(live_items)
    archive_by_id: dict[str, dict[str, Any]] = {}

    for item in previous_archive.get("items", []):
        if not isinstance(item, dict):
            continue
        normalized = normalize_archive_item(item, updated_at_bjt)
        if not normalized["id"] or match_report_id(normalized["title"], live_lookup, restricted=member_only_report(normalized)):
            continue
        archive_by_id[normalized["id"]] = normalized

    archive_lookup = build_title_lookup(live_items + list(archive_by_id.values()))
    source_counts = {
        "previous_archive_items": len(archive_by_id),
        "bank_catalog_titles": 0,
        "archive_items_added": 0,
        "archive_items_updated": 0,
        "live_matches_skipped": 0,
    }

    for title, source_path in iter_bank_catalog_titles(bank_catalog_root):
        source_counts["bank_catalog_titles"] += 1
        restricted = member_only_report({"title": title, "bank_code": Path(source_path).stem})
        if match_report_id(title, live_lookup, restricted=restricted):
            source_counts["live_matches_skipped"] += 1
            continue

        bank_code = Path(source_path).stem or "Archive"
        report_id = match_report_id(title, archive_lookup, restricted=restricted) or archive_item_id(title, bank_code)
        source_date = source_date_from_path(source_path)
        title_date = trailing_date_from_title(title)
        date_folder = title_date or source_date
        existing = archive_by_id.get(report_id)
        if existing:
            folders = set(existing.get("date_folders") or [])
            if source_date:
                folders.add(source_date)
            if title_date:
                folders.add(title_date)
            existing["date_folders"] = sorted(folders, key=sort_date_value)
            if date_folder:
                existing["date_folder"] = date_folder
            existing["last_seen_at_bjt"] = updated_at_bjt
            source_counts["archive_items_updated"] += 1
            continue

        archive_item = normalize_archive_item({
            "id": report_id,
            "title": title,
            "filename": f"{title}.pdf",
            "date_folder": date_folder,
            "date_folders": [value for value in (source_date, title_date) if value],
            "bank_code": bank_code,
            "bank_name": bank_code,
        }, updated_at_bjt)
        archive_by_id[report_id] = archive_item
        for key in title_keys(title):
            archive_lookup.setdefault(key, report_id)
        source_counts["archive_items_added"] += 1

    archive_items = sorted(archive_by_id.values(), key=archive_sort_key)
    return {
        "schema_version": 1,
        "updated_at_bjt": updated_at_bjt,
        "item_count": len(archive_items),
        "sources": source_counts,
        "items": archive_items,
    }


def catalog_with_archive_items(catalog: dict[str, Any], archive_catalog: dict[str, Any]) -> dict[str, Any]:
    live_items = [item for item in catalog.get("items", []) if item.get("id")]
    live_ids = {str(item.get("id")) for item in live_items}
    live_lookup = build_title_lookup(live_items)
    archive_items: list[dict[str, Any]] = []
    for item in archive_catalog.get("items", []):
        if not isinstance(item, dict):
            continue
        report_id = str(item.get("id") or "")
        if not report_id or report_id in live_ids:
            continue
        if match_report_id(str(item.get("title") or item.get("filename") or ""), live_lookup, restricted=member_only_report(item)):
            continue
        archive_items.append(public_catalog_item(item))
    merged = dict(catalog)
    merged["items"] = live_items + archive_items
    merged["item_count"] = len(merged["items"])
    merged["archive_item_count"] = len(archive_items)
    return merged


def mineru_source_title(item_dir: Path) -> str:
    status_path = item_dir / "status.json"
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8"))
            source_pdf = str(status.get("source_pdf") or "")
            if source_pdf:
                return strip_leading_sequence(strip_extension(Path(source_pdf).name))
        except (OSError, json.JSONDecodeError):
            pass

    markdown_path = item_dir / "source_mineru.md"
    try:
        for line in markdown_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                return stripped.lstrip("#").strip()
            if stripped:
                return stripped[:200]
    except OSError:
        return ""
    return item_dir.name


def iter_mineru_sources(root: Path) -> list[tuple[str, str, str]]:
    if not root.exists():
        return []
    sources: list[tuple[str, str, str]] = []
    for markdown_path in sorted(root.glob("*/shard_*/*/source_mineru.md")):
        item_dir = markdown_path.parent
        title = mineru_source_title(item_dir)
        try:
            text = markdown_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if title and text:
            sources.append((title, text, str(markdown_path)))
    return sources


def build_search_index(
    catalog: dict[str, Any],
    bank_catalog_root: Path,
    mineru_root: Path,
    text_limit: int,
) -> dict[str, Any]:
    items = [item for item in catalog.get("items", []) if item.get("id")]
    lookup = build_title_lookup(items)
    index_text: dict[str, list[str]] = {str(item["id"]): [] for item in items}
    source_counts = {
        "bank_catalog_titles": 0,
        "bank_catalog_matched": 0,
        "mineru_sources": 0,
        "mineru_matched": 0,
    }

    for title, _source_path in iter_bank_catalog_titles(bank_catalog_root):
        source_counts["bank_catalog_titles"] += 1
        report_id = match_report_id(title, lookup, restricted=member_only_report({"title": title, "bank_code": Path(_source_path).stem}))
        if not report_id:
            continue
        source_counts["bank_catalog_matched"] += 1
        append_unique_text(index_text[report_id], title)

    for title, text, _source_path in iter_mineru_sources(mineru_root):
        source_counts["mineru_sources"] += 1
        report_id = match_report_id(title, lookup)
        if not report_id:
            continue
        source_counts["mineru_matched"] += 1
        append_unique_text(index_text[report_id], title)
        append_unique_text(index_text[report_id], text)

    public_items: list[dict[str, str]] = []
    for report_id, chunks in sorted(index_text.items()):
        text = " ".join(chunks).strip()
        if not text:
            continue
        if text_limit > 0 and len(text) > text_limit:
            text = text[:text_limit]
        public_items.append({"id": report_id, "text": public_source_text(text)})

    return {
        "schema_version": 1,
        "updated_at_bjt": catalog.get("updated_at_bjt", ""),
        "item_count": len(public_items),
        "sources": source_counts,
        "items": public_items,
    }


def merge_search_indexes(
    previous_index: dict[str, Any],
    current_index: dict[str, Any],
    catalog: dict[str, Any],
) -> dict[str, Any]:
    catalog_ids = {str(item.get("id")) for item in catalog.get("items", []) if item.get("id")}
    previous_by_id = {
        str(item.get("id")): str(item.get("text") or "")
        for item in previous_index.get("items", [])
        if isinstance(item, dict) and item.get("id")
    }
    current_by_id = {
        str(item.get("id")): str(item.get("text") or "")
        for item in current_index.get("items", [])
        if isinstance(item, dict) and item.get("id")
    }

    merged_items: list[dict[str, str]] = []
    for report_id in sorted(catalog_ids):
        chunks: list[str] = []
        append_unique_text(chunks, previous_by_id.get(report_id, ""))
        append_unique_text(chunks, current_by_id.get(report_id, ""))
        text = " ".join(chunks).strip()
        if text:
            merged_items.append({"id": report_id, "text": text})

    sources = dict(current_index.get("sources") or {})
    sources["previous_search_entries"] = len(previous_by_id)
    sources["previous_search_entries_kept"] = sum(1 for report_id in previous_by_id if report_id in catalog_ids)
    return {
        "schema_version": 1,
        "updated_at_bjt": current_index.get("updated_at_bjt") or catalog.get("updated_at_bjt", ""),
        "item_count": len(merged_items),
        "sources": sources,
        "items": merged_items,
    }


def search_index_size_bytes(index: dict[str, Any]) -> int:
    # Keep this byte-for-byte aligned with write_json(). GitHub evaluates the
    # committed file, not a compact in-memory representation.
    return len((json.dumps(index, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def search_index_with_size_metadata(
    index: dict[str, Any],
    items: list[dict[str, Any]],
    limit_bytes: int,
    pruned_dates: list[str],
) -> dict[str, Any]:
    candidate = dict(index)
    candidate["items"] = items
    candidate["item_count"] = len(items)
    candidate["text_storage_limit_bytes"] = limit_bytes
    candidate["text_pruned_dates"] = list(pruned_dates)
    candidate["text_storage_size_bytes"] = 0
    # The recorded byte count is itself part of the JSON. Iterate until its
    # digit width and the serialized file size agree.
    for _attempt in range(8):
        measured = search_index_size_bytes(candidate)
        if candidate["text_storage_size_bytes"] == measured:
            break
        candidate["text_storage_size_bytes"] = measured
    return candidate


def limit_search_index_by_size(
    index: dict[str, Any],
    catalog: dict[str, Any],
    limit_bytes: int,
) -> dict[str, Any]:
    if limit_bytes <= 0:
        return search_index_with_size_metadata(index, list(index.get("items", [])), 0, [])

    id_to_date = {
        str(item.get("id")): str(item.get("date_folder") or "")
        for item in catalog.get("items", [])
        if item.get("id")
    }
    items = list(index.get("items", []))
    pruned_dates: list[str] = []

    candidate_index = search_index_with_size_metadata(index, items, limit_bytes, pruned_dates)
    while items and candidate_index["text_storage_size_bytes"] > limit_bytes:
        dates = sorted({id_to_date.get(str(item.get("id")), "") for item in items}, key=sort_date_value)
        oldest = dates[0]
        pruned_dates.append(oldest)
        items = [item for item in items if id_to_date.get(str(item.get("id")), "") != oldest]
        candidate_index = search_index_with_size_metadata(index, items, limit_bytes, pruned_dates)
    return candidate_index


def sort_date_value(value: str) -> tuple[int, int, str]:
    text = str(value or "")
    match = re.fullmatch(r"\d{6}", text)
    if match:
        return 0, int(f"20{text}"), text
    match = re.fullmatch(r"\d{8}", text)
    if match:
        return 0, int(text), text
    return 1, 0, text


def merge_history_catalog(
    catalog: dict[str, Any],
    history_catalog_path: Path,
    history_text_dir: Path,
    retired_ids: set[str] | None = None,
) -> tuple[dict[str, Any], dict[str, str], dict[str, int]]:
    """Merge the one-time ib_rpt_history import into the public catalog.

    History reports that title-match a live Dropbox report are dropped from the
    catalog (the live record wins, it may still have a PDF) and their search
    text is re-attached to the live report id instead. Runs before the archive
    catalog merge so archive title records duplicating history are also skipped.
    """
    stats = {"history_total": 0, "history_deduped": 0, "history_added": 0, "history_texts": 0}
    if not history_catalog_path.exists():
        return catalog, {}, stats

    history = load_json_default(history_catalog_path, {"items": []})
    live_items = [item for item in catalog.get("items", []) if item.get("id")]
    history_items = [item for item in history.get("items", []) if item.get("id")]
    stats["history_total"] = len(history_items)

    if retired_ids is not None:
        retired_ids.update(retired_report_ids(history))
        live_items = [item for item in live_items if item["id"] not in retired_ids]
    lookup = build_title_lookup(live_items)
    live_ids = {str(item["id"]) for item in live_items}
    seen_history_ids: set[str] = set()
    id_remap: dict[str, str] = {}
    added_items: list[dict[str, Any]] = []
    for item in history_items:
        history_id = str(item["id"])
        if history_id in seen_history_ids or (retired_ids is not None and history_id in retired_ids):
            continue
        seen_history_ids.add(history_id)
        # Published catalogs already contain history rows. Identity takes
        # precedence over ambiguous/date-stripped title matches on a refresh.
        if history_id in live_ids:
            id_remap[history_id] = history_id
            continue
        live_id = match_report_id(str(item.get("title") or ""), lookup, restricted=member_only_report(item))
        if live_id:
            id_remap[history_id] = live_id
        else:
            added_items.append(public_catalog_item(item))
    stats["history_deduped"] = len(id_remap)
    stats["history_added"] = len(added_items)

    merged = dict(catalog)
    merged_items = live_items + added_items
    merged_items.sort(
        key=lambda item: (str(item.get("date_folder") or ""), str(item.get("title") or "").lower()),
        reverse=True,
    )
    merged["items"] = merged_items
    merged["item_count"] = len(merged_items)

    texts: dict[str, str] = {}
    if history_text_dir.exists():
        for shard_path in sorted(history_text_dir.glob("shard_*.json.gz")):
            mapping = json.loads(gzip.decompress(shard_path.read_bytes()).decode("utf-8"))
            for history_id, text in mapping.items():
                if not text or (retired_ids is not None and history_id in retired_ids):
                    continue
                target = id_remap.get(str(history_id), str(history_id))
                existing = texts.get(target)
                if existing:
                    if text not in existing:
                        texts[target] = f"{existing} {text}"
                else:
                    texts[target] = text
    stats["history_texts"] = len(texts)
    return merged, texts, stats


def build_history_search_index(
    catalog: dict[str, Any],
    texts: dict[str, str],
    limit_bytes: int,
) -> dict[str, Any]:
    index = {
        "schema_version": 1,
        "updated_at_bjt": catalog.get("updated_at_bjt", ""),
        "item_count": len(texts),
        "items": [{"id": report_id, "text": public_source_text(text)} for report_id, text in sorted(texts.items())],
    }
    return limit_search_index_by_size(index=index, catalog=catalog, limit_bytes=limit_bytes)


def search_index_month(value: Any) -> str:
    compact = re.sub(r"[^0-9]", "", str(value or ""))
    if re.fullmatch(r"\d{6}", compact):
        return compact[:4]
    if re.fullmatch(r"\d{8}", compact):
        return compact[2:6]
    return "0000"


def search_index_date(value: Any) -> str:
    compact = re.sub(r"[^0-9]", "", str(value or ""))
    if re.fullmatch(r"\d{6}", compact):
        return compact
    if re.fullmatch(r"\d{8}", compact):
        return compact[2:]
    return "000000"


def write_search_index_shards(
    index: dict[str, Any],
    catalog: dict[str, Any],
    output_dir: Path,
    partition: str = "month",
) -> dict[str, Any]:
    """Split a size-capped text index into bounded monthly or daily files."""
    if partition not in {"month", "day"}:
        raise ValueError("Search-index shard partition must be month or day")
    id_to_partition: dict[str, str] = {}
    for item in catalog.get("items", []):
        report_id = str(item.get("id") or "")
        if report_id:
            id_to_partition[report_id] = (
                search_index_date(item.get("date_folder"))
                if partition == "day"
                else search_index_month(item.get("date_folder"))
            )

    groups: dict[str, list[dict[str, str]]] = {}
    for entry in index.get("items", []):
        partition_key = id_to_partition.get(str(entry.get("id")), "000000" if partition == "day" else "0000")
        groups.setdefault(partition_key, []).append(entry)

    output_dir.mkdir(parents=True, exist_ok=True)
    shards: list[dict[str, Any]] = []
    for partition_key in sorted(groups, reverse=True):
        chunks: list[list[dict[str, str]]] = []
        current: list[dict[str, str]] = []
        current_bytes = len(b'{"items":[]}')
        for entry in groups[partition_key]:
            entry_bytes = len(json.dumps(entry, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if current and current_bytes + entry_bytes + 1 > SEARCH_INDEX_SHARD_MAX_BYTES:
                chunks.append(current)
                current = []
                current_bytes = len(b'{"items":[]}')
            current.append(entry)
            current_bytes += entry_bytes + (1 if len(current) > 1 else 0)
        if current:
            chunks.append(current)
        multi_part = len(chunks) > 1
        for part_index, chunk in enumerate(chunks, 1):
            suffix = f"-{part_index:04d}" if multi_part else ""
            filename = f"shard_{partition_key}{suffix}.json"
            payload = json.dumps({"items": chunk}, ensure_ascii=False, separators=(",", ":"))
            payload_bytes = len(payload.encode("utf-8"))
            # A single extracted record can exceed the target. Keep it isolated
            # so all ordinary shards remain bounded without truncating text.
            if len(chunk) > 1 and payload_bytes > SEARCH_INDEX_SHARD_MAX_BYTES:
                raise ValueError("Search-index shard exceeds its byte cap")
            (output_dir / filename).write_text(payload, encoding="utf-8")
            shard_row = {
                "file": filename,
                "item_count": len(chunk),
                "bytes": payload_bytes,
            }
            shard_row["date" if partition == "day" else "month"] = partition_key
            if multi_part:
                shard_row["part"] = part_index
            shards.append(shard_row)

    manifest = {
        "schema_version": 1,
        "updated_at_bjt": index.get("updated_at_bjt", ""),
        "item_count": index.get("item_count", 0),
        "text_storage_limit_bytes": index.get("text_storage_limit_bytes", 0),
        "text_storage_size_bytes": index.get("text_storage_size_bytes", 0),
        "text_pruned_dates": index.get("text_pruned_dates", []),
        "partition": partition,
        "total_bytes": sum(shard["bytes"] for shard in shards),
        "shards": shards,
    }
    write_json(output_dir / "manifest.json", manifest)
    return manifest


def write_history_search_shards(
    history_index: dict[str, Any],
    catalog: dict[str, Any],
    output_dir: Path,
) -> dict[str, Any]:
    """Keep the public helper name used by the browser-history build/tests."""
    return write_search_index_shards(
        index=history_index,
        catalog=catalog,
        output_dir=output_dir,
    )


def catalog_metadata(catalog: dict[str, Any]) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for item in catalog.get("items", []):
        public_item = public_catalog_item(item)
        items.append(public_item)
    # Storage quotas, aggregate usage and pruning details are operational
    # metadata.  They are served to the exact admin-a account by the Worker
    # and must never be embedded in the public Pages catalog.
    return {
        "schema_version": catalog.get("schema_version", 1),
        "updated_at_bjt": catalog.get("updated_at_bjt", ""),
        "item_count": len(items),
        "items": items,
    }


def public_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    return public_catalog_projection({**catalog_metadata(catalog), "retired_report_ids": sorted(retired_report_ids(catalog))})


def public_catalog_preview(catalog: dict[str, Any], limit: int = CATALOG_PREVIEW_LIMIT) -> dict[str, Any]:
    """Small, public first-paint catalog; the browser replaces it with the complete catalog."""
    complete = public_catalog(catalog)
    sorted_items = sorted(
        complete["items"],
        key=lambda item: (
            date_folder_to_iso(str(item.get("date_folder") or "")),
            str(item.get("server_modified") or item.get("last_seen_at_bjt") or ""),
            normalize_search_text(item_display_title(item)),
        ),
        reverse=True,
    )
    preview_items = sorted_items[:max(0, int(limit))]
    return {
        "schema_version": 1,
        "updated_at_bjt": complete.get("updated_at_bjt", ""),
        "item_count": len(preview_items),
        "total_item_count": complete.get("item_count", 0),
        "items": preview_items,
    }


def public_recommendation_catalog(catalog: dict[str, Any]) -> dict[str, Any]:
    """Return the compact, non-blocking candidate pool used by doc recommendations."""
    items = [
        {key: public_source_text(item.get(key)) if key in PUBLIC_CATALOG_TEXT_KEYS else item.get(key)
         for key in RECOMMENDATION_ITEM_KEYS if key in item}
        for item in catalog.get("items", [])
        if isinstance(item, dict) and item.get("id") and not member_only_report(item)
    ]
    return {
        "schema_version": 1,
        "updated_at_bjt": catalog.get("updated_at_bjt", ""),
        "item_count": len(items),
        "items": items,
    }


def report_detail_shard_key(report_id: str) -> str:
    """Return the browser-safe two-character shard used by report.html."""
    normalized = re.sub(r"[^a-z0-9]", "_", str(report_id or "").lower())
    return normalized[:REPORT_DETAIL_SHARD_PREFIX_LENGTH].ljust(REPORT_DETAIL_SHARD_PREFIX_LENGTH, "_")


def write_report_detail_shards(
    output: Path,
    items: list[dict[str, Any]],
    related_reports: dict[str, list[dict[str, Any]]],
    updated_at_bjt: str,
) -> None:
    """Write small report-detail payloads so report.html never needs the full catalog."""
    shards: dict[str, dict[str, Any]] = {}
    for item in items:
        report_id = str(item.get("id") or "")
        if not report_id:
            continue
        public_item = public_catalog_item(item)
        public_related = [
            public_catalog_item(related)
            for related in related_reports.get(report_id, [])
        ]
        shards.setdefault(report_detail_shard_key(report_id), {})[report_id] = {
            "item": public_item,
            "related": public_related,
        }

    shard_dir = output / "data" / "report_details"
    for shard_key, reports in sorted(shards.items()):
        write_json(shard_dir / f"{shard_key}.json", {
            "schema_version": 1,
            "updated_at_bjt": updated_at_bjt,
            "reports": reports,
        })


def public_password_rules(rules: dict[str, Any]) -> dict[str, Any]:
    groups = []
    for group in rules.get("groups", []):
        password_hash = group.get("password_sha256")
        if password_hash == "REPLACE_WITH_SHA256_HASH":
            password_secret = os.getenv("PASSWORD_SECRET", "")
            download_password = os.getenv("PORTAL_DOWNLOAD_PASSWORD", "")
            if password_secret and download_password:
                password_hash = hashlib.sha256(f"{password_secret}:{download_password}".encode("utf-8")).hexdigest()
        groups.append({
            "id": group.get("id"),
            "label": public_brand_text(group.get("label"), f"{BLOG_PUBLIC_BRAND} 默认"),
            "password_sha256": password_hash,
            "active": bool(group.get("active", True)),
        })
    return {
        "schema_version": rules.get("schema_version", 1),
        "hash_rule": rules.get("hash_rule", "sha256(PASSWORD_SECRET + ':' + plain_password)"),
        "default_group": rules.get("default_group", "default"),
        "groups": groups,
    }


def date_folder_to_iso(value: str) -> str:
    text = str(value or "").strip()
    if re.fullmatch(r"\d{6}", text):
        return f"20{text[:2]}-{text[2:4]}-{text[4:6]}"
    if re.fullmatch(r"20\d{6}", text):
        return f"{text[:4]}-{text[4:6]}-{text[6:8]}"
    if re.fullmatch(r"20\d{2}-\d{2}-\d{2}", text):
        return text
    return ""


def bjt_timestamp_to_date(value: str) -> str:
    match = re.search(r"(20\d{2})-(\d{2})-(\d{2})", str(value or ""))
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}" if match else ""


def item_published_date(item: dict[str, Any]) -> str:
    """Return a source-supplied publication date, never an archive folder date."""
    match = re.search(r"(20\d{2}-\d{2}-\d{2})", str(item.get("published_at") or ""))
    if not match:
        return ""
    try:
        return datetime.strptime(match.group(1), "%Y-%m-%d").date().isoformat()
    except ValueError:
        return ""


def item_lastmod(item: dict[str, Any], fallback: str = "") -> str:
    return (
        bjt_timestamp_to_date(str(item.get("server_modified") or ""))
        or date_folder_to_iso(str(item.get("date_folder") or ""))
        or bjt_timestamp_to_date(str(item.get("first_seen_at_bjt") or ""))
        or bjt_timestamp_to_date(str(item.get("last_seen_at_bjt") or ""))
        or fallback
    )


def valid_page_date(value: str) -> str:
    candidate = bjt_timestamp_to_date(value)
    if not candidate:
        return ""
    try:
        return date.fromisoformat(candidate).isoformat()
    except ValueError:
        return ""


def page_template_lastmod(*source_dates: str) -> str:
    candidates = [SEO_PAGE_TEMPLATE_REVISION_DATE]
    candidates.extend(
        valid
        for value in source_dates
        if (valid := valid_page_date(str(value or "")))
    )
    return max(candidates)


def report_page_lastmod(item: dict[str, Any]) -> str:
    """Return report source freshness with the stable template revision floor."""
    return page_template_lastmod(item_lastmod(item))


def first_listing(item: dict[str, Any], snapshot: str) -> str:
    """Only verified, prospective timestamps. Never invent a date from a rebuild."""
    stamp = str(item.get("first_seen_at_bjt") or "")
    if (stamp < "2026-12-30" or not re.fullmatch("[a-f0-9]{24}", str(item.get("id") or ""))
            or not re.fullmatch(r"20\d\d-\d\d-\d\d (?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d \+0800", stamp)
            or not valid_page_date(stamp) or stamp[:10] > valid_page_date(snapshot)):
        return ""
    return stamp


def listing_lastmod(item: dict[str, Any], snapshot: str, articles: list[dict[str, Any]] | None = None) -> str:
    """The public page can be newer than the report it describes."""
    modified = max(report_page_lastmod(item), first_listing(item, snapshot)[:10])
    # Only a reciprocal link actually shown in the published page can move its date.
    for article in (articles or [])[:6]:
        if (article.get("source_binding") == ISSUE_BINDING and article.get("_source_status") == "matched"
                and article.get("source_report_id") == item.get("id")):
            day = blog_source_lastmod(article)
            if modified < day <= valid_page_date(snapshot):
                modified = day
    return modified


def discovery_order(item: dict[str, Any], snapshot: str, fallback: str = "") -> tuple[str, str]:
    stamp = first_listing(item, snapshot)
    return max(item_lastmod(item, fallback), stamp[:10]), stamp


def recent_index_copies(rows, snapshot: str) -> set[str]:
    """Only for new, public recommendations. Leave the searchable catalog intact."""
    recent = [row for row in rows if first_listing(row, snapshot)]
    indexes = [r for r in recent if r.get("available") is False and r.get("pdf_archived") is True]
    if not indexes:
        return set()
    issues = ReportSourceIndex(recent, INSTITUTION_HUBS)
    hide = set()
    for row in indexes:
        original = issues.available_counterpart(row, lambda record: not member_only_report(record))
        if not original:
            continue
        # Do not collapse a discrepancy between an explicit publication date
        # and the dated source name. Never use the later intake as a new date.
        day = date_folder_to_iso(str(row["title"])[-6:])
        if not day or any(x.get("published_at") and item_published_date(x) != day for x in (row, original)):
            continue
        hide.add(row["id"])
    return hide


def featured_reports(rows, snapshot: str, limit: int, used=frozenset()):
    """Preserve order and fill freed places from the same eligible list."""
    copies = recent_index_copies(rows[:2 * limit + len(used)], snapshot)
    selected = []
    for row in rows:
        if row["id"] not in copies and row["id"] not in used:
            selected.append(row)
            if len(selected) == limit:
                break
    return selected


def blog_source_lastmod(article: dict[str, Any]) -> str:
    return (
        valid_page_date(str(article.get("last_date") or ""))
        or valid_page_date(str(article.get("date") or ""))
    )


def blog_page_lastmod(article: dict[str, Any]) -> str:
    """Return canonical Blog source freshness with the template revision floor."""
    return page_template_lastmod(blog_source_lastmod(article))


def hub_page_lastmod(
    items: list[dict[str, Any]],
    blog_articles: list[dict[str, Any]] | None = None,
) -> str:
    """Return freshness for a canonical collection page and all its sources."""
    return page_template_lastmod(
        *(item_lastmod(item) for item in items),
        *(blog_source_lastmod(article) for article in (blog_articles or [])),
    )


def xml_escape(value: str) -> str:
    return html_escape(str(value or ""), quote=True)


def url_join(base_url: str, path: str) -> str:
    base = base_url.rstrip("/") or SITE_BASE_URL
    clean = "/" + str(path or "").lstrip("/")
    return f"{base}{clean}"


def report_seo_path(report_id: str) -> str:
    return f"reports/{quote(str(report_id), safe='')}.html"


def catalog_display_title(item: dict[str, Any]) -> str:
    original = str(item.get("title") or item.get("filename") or "")
    title = compact_space(str(item.get("title_zh") or original or "研究报告"))
    return repair_institution_prefix(original, title, INSTITUTION_HUBS)


def item_source_title(item: dict[str, Any]) -> str:
    title = compact_space(str(item.get("title") or item.get("filename") or ""))
    return strip_extension(title)


def normalized_alias_matches(value: str, alias: str) -> bool:
    normalized_value = normalize_search_text(value)
    normalized_alias = normalize_search_text(alias)
    if not normalized_value or not normalized_alias:
        return False
    alias_tokens = normalized_alias.split()
    # Short Latin bank codes must match a complete token so MS does not match
    # an unrelated word.  Chinese aliases and full names remain useful inside
    # longer labels such as "高盛集团" or "Citi Research".
    if normalized_alias.isascii() and len(alias_tokens) == 1 and len(normalized_alias) <= 4:
        return normalized_alias in normalized_value.split()
    return normalized_alias in normalized_value


def institution_hub_for_values(*values: str) -> dict[str, Any] | None:
    candidates = [compact_space(str(value or "")) for value in values if compact_space(str(value or ""))]
    for definition in INSTITUTION_HUBS:
        if any(
            normalized_alias_matches(value, str(alias))
            for value in candidates
            for alias in definition["aliases"]
        ):
            return definition
    return None


def institution_hub_for_item(item: dict[str, Any]) -> dict[str, Any] | None:
    return institution_hub_for_values(
        str(item.get("bank_code") or ""),
        str(item.get("bank_name") or ""),
    )


def institution_hub_path(definition: dict[str, Any]) -> str:
    return f"reports/institutions/{definition['slug']}/"


def institution_display_name(definition: dict[str, Any]) -> str:
    return f"{definition['name']} · {definition['name_zh']}"


def topic_hub_for_label(value: str) -> dict[str, str] | None:
    key = normalize_search_text(value)
    return next(
        (definition for definition in TOPIC_HUBS if normalize_search_text(definition["label"]) == key),
        None,
    )


def topic_hub_path(definition: dict[str, str]) -> str:
    return f"reports/topics/{definition['slug']}/"


def item_institution(item: dict[str, Any]) -> str:
    definition = institution_hub_for_item(item)
    if definition:
        return institution_display_name(definition)
    bank_code = compact_space(str(item.get("bank_code") or ""))
    bank_name = compact_space(str(item.get("bank_name") or ""))
    if bank_code and bank_name and normalize_search_text(bank_code) != normalize_search_text(bank_name):
        return f"{bank_code} · {bank_name}"
    return bank_name or bank_code or "研究机构"


def is_bernstein_item(item: dict[str, Any]) -> bool:
    definition = institution_hub_for_item(item)
    return bool(definition and definition["slug"] == "bernstein")


def is_bernstein_text(value: str) -> bool:
    definition = next(item for item in INSTITUTION_HUBS if item["slug"] == "bernstein")
    return any(normalized_alias_matches(value, str(alias)) for alias in definition["aliases"])


def blog_institution_alias_matches(value: str, alias: str) -> bool:
    """Match editorial text without treating short bank codes as entities."""
    return normalized_blog_institution_alias_matches(
        normalize_search_text(value), normalize_search_text(alias),
    )


def normalized_blog_institution_alias_matches(normalized_value: str, normalized_alias: str) -> bool:
    if not normalized_value or not normalized_alias:
        return False
    if normalized_alias.isascii():
        # GS / MS / DB and similar codes are useful in structured catalog
        # fields, but are too ambiguous in long-form editorial text. Full
        # Latin names must still occupy complete normalized word boundaries.
        if len(normalized_alias.replace(" ", "")) <= 4:
            return False
        return f" {normalized_alias} " in f" {normalized_value} "
    return normalized_alias in normalized_value


def blog_related_institution_hubs(
    title: str,
    digest: str,
    content_text: str,
) -> list[dict[str, Any]]:
    """Return up to four controlled institution hubs ranked by field prominence."""
    # Each article body is shared by every alias check; normalize it once.
    fields = tuple(normalize_search_text(value) for value in (title, digest, content_text))
    matches: list[tuple[int, int, dict[str, Any]]] = []
    for definition_index, definition in enumerate(INSTITUTION_HUBS):
        if definition["slug"] == "jefferies":
            continue
        aliases = tuple(normalize_search_text(str(alias)) for alias in definition["aliases"])
        field_index = next(
            (
                index
                for index, value in enumerate(fields)
                if any(
                    normalized_blog_institution_alias_matches(value, alias)
                    for alias in aliases
                )
            ),
            None,
        )
        if field_index is not None:
            matches.append((field_index, definition_index, definition))
    matches.sort(key=lambda row: (row[0], row[1]))
    return [definition for _, _, definition in matches[:4]]


def blog_related_topic_hubs(
    title: str,
    digest: str,
    content_text: str,
) -> list[dict[str, str]]:
    """Use the article's main subject, not incidental body/footer keywords."""
    del content_text
    labels = editorial_topic_labels(title, digest, SEO_INDUSTRY_RULES)
    return [definition for label in labels if (definition := topic_hub_for_label(label))]


def market_title(item: dict[str, Any], title: str) -> str:
    # This term names a group of investors in equity research. Preserve the
    # underlying catalog value used by existing saved searches and filenames.
    if "国足" in title:
        source = item_source_title(item)
        if (re.search(r"\b(?:Chinese|China(?:['’]s)?)\s+national team\b", source, re.I)
                and re.search(r"\b(?:equity markets?|A[- ]shares?|ETFs?)\b", source, re.I)
                and not re.search(r"\b(?:sport\w*|football|soccer|FIFA|World Cup|sponsors?\w*)\b", source, re.I)):
            title = title.replace("国足", "国家队")
    return title


def item_display_title(item: dict[str, Any]) -> str:
    title = market_title(item, catalog_display_title(item))
    if not new_source_record(item):
        return title
    original = item_source_title(item)
    if not item.get("title_zh") and (cover := public_cover_title(item)):
        return cover
    # A filename suffix may be a processing day instead of an issue date.
    stamp = re.search(r"[-–—_]\s*(\d{6})$", original)
    if stamp and valid_page_date(date_folder_to_iso(stamp[1])):
        title = re.sub(r"\s*[-–—_]\s*" + stamp[1] + r"$", "", title).strip() or title
    if (re.search(r"\badvanced packaging\b", original, re.I)
            and re.search(r"\b(?:chip|semiconductor|TCB|CoWoS|wafer|HBM|ASMPT|TSMC)\b", original, re.I)):
        title = re.sub(r"(?:高级|先进)包装", "先进封装", title)
    return title


def report_browser_title(item: dict[str, Any]) -> str:
    title = discovery_title(blog_title_core(item_display_title(item)), item_source_title(item),
                            institution_hub_for_item(item), INSTITUTION_HUBS)
    if new_source_record(item) and (issued := item_published_date(item)) and issued not in title:
        title += f"（{issued}）"
    return f"{title} | {BLOG_PUBLIC_BRAND}"


def reading_browser_title(article: dict[str, Any]) -> str:
    title = blog_public_title(str(article.get("title") or ""))
    report = article.get("_source_report")
    if article.get("bbg_script") or article.get("_source_status") != "matched" or not isinstance(report, dict):
        return title
    return blog_public_title(discovery_title(blog_title_core(title), item_source_title(report),
                                             institution_hub_for_item(report), INSTITUTION_HUBS, reading=True))


def item_institution_schema(item: dict[str, Any], base_url: str = SITE_BASE_URL) -> dict[str, Any] | None:
    definition = institution_hub_for_item(item)
    if definition:
        return {
            "@type": "Organization",
            "@id": f"{url_join(base_url, institution_hub_path(definition))}#organization",
            "name": definition["name"],
            "alternateName": list(dict.fromkeys((definition["name_zh"], *definition["aliases"]))),
        }
    bank_code = compact_space(str(item.get("bank_code") or ""))
    bank_name = compact_space(str(item.get("bank_name") or ""))
    if not bank_code and not bank_name:
        return None
    organization: dict[str, Any] = {
        "@type": "Organization",
        "name": bank_name or bank_code,
    }
    if bank_code and bank_name and normalize_search_text(bank_code) != normalize_search_text(bank_name):
        organization["alternateName"] = bank_code
    return organization


def item_industry(item: dict[str, Any]) -> str:
    explicit = compact_space(str(item.get("industry") or item.get("sector") or item.get("category") or ""))
    if explicit:
        return explicit
    searchable = compact_space(
        " ".join(
            str(item.get(key) or "")
            for key in ("title", "title_zh", "filename")
        )
    )
    for label, pattern in SEO_INDUSTRY_RULES:
        if pattern.search(searchable):
            return label
    return "Other"


def item_page_label(item: dict[str, Any]) -> str:
    page_count = item.get("page_count")
    try:
        count = int(page_count)
    except (TypeError, ValueError):
        return "页数待识别"
    return f"{count}页"


def item_availability_label(item: dict[str, Any]) -> str:
    if item.get("available") and not item.get("pdf_archived"):
        return "PDF可用"
    return "文字索引可检索，PDF状态以报告详情页实时核验为准"


def item_listing_date(item: dict[str, Any]) -> str:
    if new_source_record(item):
        # The detail URL and the guest summary both use the catalog's folder
        # date. First site intake is a separate metric for arrival ordering.
        return valid_page_date(date_folder_to_iso(str(item.get("date_folder") or ""))) or item["first_seen_at_bjt"][:10]
    return date_folder_to_iso(str(item.get("date_folder") or ""))


def item_meta_description(item: dict[str, Any]) -> str:
    title = item_display_title(item)
    if new_source_record(item):
        summary = report_citable_summary(item)
        return summary if public_cover_title(item) else f"{title} · {summary}"
    institution = item_institution(item)
    industry = item_industry(item)
    report_date = date_folder_to_iso(str(item.get("date_folder") or "")) or str(item.get("date_folder") or "")
    return compact_space(
        f"{institution}报告《{title}》，研究主题为{industry}，收录日期为{report_date}，"
        f"{item_page_label(item)}。{item_availability_label(item)}。"
        f"{BLOG_PUBLIC_BRAND}提供中文标题、英文标题、报告信息和相关研究索引。"
    )[:280]


def item_summary(item: dict[str, Any]) -> str:
    report_date = date_folder_to_iso(str(item.get("date_folder") or "")) or str(item.get("date_folder") or "")
    return compact_space(
        f"本索引记录的来源机构为{item_institution(item)}，主题为{item_industry(item)}，"
        f"收录日期为{report_date}，{item_page_label(item)}。"
        "本页整理中英文标题、研究机构、主题分类、页数和可用状态，便于中文检索及相关研究发现。"
    )


def report_citable_summary(item: dict[str, Any]) -> str:
    """Return a compact, source-bounded summary suitable for search snippets."""
    if new_source_record(item):
        heading = public_cover_title(item)
        facts = [item_institution(item) + (f"《{heading}》" if heading else "")]
        if issued := item_published_date(item):
            facts.append(f"{issued} 发布")
        facts.append(item_page_label(item))
        facts.append(f"目录收录日期为{item_listing_date(item)}")
        facts.append(item_availability_label(item))
        return " · ".join(facts)
    report_date = date_folder_to_iso(str(item.get("date_folder") or "")) or "日期待核验"
    return compact_space(
        f"索引于{report_date}收录了{item_institution(item)}的《{item_display_title(item)}》，"
        f"归入{item_industry(item)}主题，共{item_page_label(item)}。"
        f"当前索引状态：{item_availability_label(item)}。"
    )


def page_count(total_items: int, page_size: int) -> int:
    return max(1, (max(0, total_items) + page_size - 1) // page_size)


def collection_page_path(root: str, page_number: int) -> str:
    clean_root = str(root or "").strip("/")
    return f"{clean_root}/" if page_number <= 1 else f"{clean_root}/page-{page_number}.html"


def collection_page_href(page_number: int) -> str:
    return "./" if page_number <= 1 else f"page-{page_number}.html"


def pagination_numbers(current: int, total: int) -> list[int | None]:
    if total <= 7:
        return list(range(1, total + 1))
    visible = {1, total, *range(max(1, current - 2), min(total, current + 2) + 1)}
    values: list[int | None] = []
    previous = 0
    for number in sorted(visible):
        if previous and number - previous > 1:
            values.append(None)
        values.append(number)
        previous = number
    return values


def render_collection_pagination(current: int, total: int, label: str) -> str:
    if total <= 1:
        return ""
    links: list[str] = []
    if current > 1:
        links.append(
            f'<a class="secondary-button" href="{collection_page_href(current - 1)}" rel="prev">上一页</a>'
        )
    for number in pagination_numbers(current, total):
        if number is None:
            links.append('<span aria-hidden="true">…</span>')
            continue
        current_attr = ' aria-current="page"' if number == current else ""
        links.append(
            f'<a class="secondary-button" href="{collection_page_href(number)}"{current_attr}>{number}</a>'
        )
    if current < total:
        links.append(
            f'<a class="secondary-button" href="{collection_page_href(current + 1)}" rel="next">下一页</a>'
        )
    return (
        f'<nav class="pagination-bar collection-pagination" aria-label="{html_escape(label, quote=True)}">'
        + "".join(links)
        + "</nav>"
    )


def stable_section_anchor(prefix: str, value: str) -> str:
    digest = hashlib.sha1(normalize_search_text(value).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}-{digest}"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def render_json_ld(data: dict[str, Any]) -> str:
    # JSON-LD lives in an HTML raw-text element. Escape markup-significant
    # characters so draft metadata can never terminate the script element.
    return (
        json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def report_keywords(item: dict[str, Any]) -> str:
    values = [
        item_institution(item),
        item_industry(item),
        str(item.get("bank_code") or ""),
        str(item.get("bank_name") or ""),
        market_title(item, str(item.get("title_zh") or "")),
        str(item.get("title") or ""),
        "金融研报",
        "金融研報",
        "投資銀行研報",
        "股票研究",
        "總體經濟研究",
        "宏观策略",
        "行业研究",
        "公司研究",
        "Chinese financial research",
        "investment bank research",
        "equity research",
        "macro research",
        "industry research",
    ]
    seen: set[str] = set()
    keywords: list[str] = []
    for value in values:
        clean = compact_space(value)
        key = normalize_search_text(clean)
        if clean and key and key not in seen:
            keywords.append(clean)
            seen.add(key)
    return ", ".join(keywords[:18])


def report_detail_path(item: dict[str, Any]) -> str:
    """Use precisely the public preview already attached to the canonical record."""
    report_id = str(item.get("id") or "")
    detail_params: dict[str, str] = {"id": report_id}
    preview_values = {
        "title": str(item.get("title") or item_source_title(item) or item_display_title(item))[:300],
        "title_zh": str(item.get("title_zh") or "")[:300],
        "filename": str(item.get("filename") or "")[:300],
        "date_folder": str(item.get("date_folder") or "")[:32],
        "bank_code": str(item.get("bank_code") or "")[:120],
        "bank_name": str(item.get("bank_name") or "")[:120],
        "industry": str(item.get("industry") or item.get("sector") or item.get("category") or "")[:120],
        "page_count": str(item.get("page_count") or "")[:16],
        "size_bytes": str(item.get("size_bytes") or "")[:24],
    }
    detail_params.update({key: value for key, value in preview_values.items() if value})
    for key in ("available", "pdf_archived"):
        if key in item and item.get(key) is not None:
            detail_params[key] = "1" if bool(item.get(key)) else "0"
    return f"report.html?{urlencode(detail_params)}"


def render_report_seo_page(
    item: dict[str, Any],
    base_url: str,
    generated_date: str,
    related_items: list[dict[str, Any]] | None = None,
    source_articles: list[dict[str, Any]] | None = None,
) -> str:
    report_id = str(item.get("id") or "")
    seen = first_listing(item, generated_date)
    if not seen and new_source_record(item):
        # A future timestamp in a restored snapshot cannot enroll this render.
        item = {**item, "first_seen_at_bjt": ""}
    title = item_display_title(item)
    cover = public_cover_title(item)
    source_title = cover or item_source_title(item)
    canonical = url_join(base_url, report_seo_path(report_id))
    detail_href = "../" + report_detail_path(item)
    access_href = f"../report.html?{urlencode({'id': report_id, 'request': 'access'})}"
    membership_href = f"../report.html?{urlencode({'id': report_id, 'request': 'membership'})}"
    search_href = f"../?{urlencode({'q': catalog_display_title(item)[:200]})}"
    text_only = not (bool(item.get("available")) and not bool(item.get("pdf_archived")))
    # Enroll only prospective first intakes with a working detail route.
    # Source modification dates and re-render time cannot enroll older pages.
    entry_flag = ""
    if seen and not text_only and item.get("available") is True and not member_only_report(item):
        entry_flag = ' data-detail-entry="1"'
    search_rel = ' rel="nofollow"' if seen else ""
    description = item_meta_description(item)
    citable_summary = report_citable_summary(item)
    summary_line = description
    extra_summary = f"""
        <h2>核心信息（可引用）</h2>
        <p>{html_escape(citable_summary)}</p>"""
    if new_source_record(item):
        summary_line = citable_summary
        extra_summary = ""
    browser_title = report_browser_title(item)
    date_iso = item_listing_date(item)
    published_date = item_published_date(item)
    lastmod = listing_lastmod(item, generated_date, source_articles)
    institution = item_institution(item)
    industry = item_industry(item)
    institution_schema = item_institution_schema(item, base_url)
    institution_definition = institution_hub_for_item(item)
    topic_definition = topic_hub_for_label(industry)
    institution_href = (
        f"institutions/{institution_definition['slug']}/"
        if institution_definition
        else f"topics.html#{stable_section_anchor('institution', institution)}"
    )
    topic_href = (
        f"topics/{topic_definition['slug']}/"
        if topic_definition
        else f"topics.html#{stable_section_anchor('topic', industry)}"
    )
    report_json_ld = {
        "@type": "Report",
        "@id": f"{canonical}#report",
        "name": title,
        "headline": title,
        "description": description,
        "abstract": citable_summary,
        "url": canonical,
        "mainEntityOfPage": {"@id": f"{canonical}#webpage"},
        "identifier": report_id,
        "dateModified": report_page_lastmod(item),
        "inLanguage": ["zh-Hans", "en"],
        "genre": "金融研究报告",
        "keywords": report_keywords(item),
        "about": [{"@type": "Thing", "name": industry}],
        "creditText": institution,
        "conditionsOfAccess": item_availability_label(item),
        "sdPublisher": {
            "@type": "Organization",
            "@id": f"{url_join(base_url, '/')}#organization",
            "name": BLOG_PUBLIC_BRAND,
            "url": url_join(base_url, "/"),
        },
        "isAccessibleForFree": False,
    }
    if source_articles:
        report_json_ld["subjectOf"] = [
            {"@type": "BlogPosting", "url": url_join(base_url, f"blog/{article['slug']}.html"),
             "headline": blog_public_title(str(article.get("title") or ""))}
            for article in source_articles[:6]
        ]
    if institution_schema:
        report_json_ld["publisher"] = institution_schema
        report_json_ld["about"].append(institution_schema)
    if source_title and source_title != title:
        report_json_ld["alternateName"] = source_title
    if published_date:
        report_json_ld["datePublished"] = published_date
    try:
        report_pages = int(item.get("page_count"))
    except (TypeError, ValueError):
        report_pages = 0
    if report_pages > 0:
        report_json_ld["pagination"] = f"1-{report_pages}"
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "WebPage",
                "@id": f"{canonical}#webpage",
                "name": browser_title,
                "description": description,
                "url": canonical,
                "dateModified": lastmod,
                "inLanguage": "zh-Hans",
                "isAccessibleForFree": True,
                "mainEntity": {"@id": f"{canonical}#report"},
                "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
                "publisher": {
                    "@type": "Organization",
                    "@id": f"{url_join(base_url, '/')}#organization",
                    "name": BLOG_PUBLIC_BRAND,
                    "url": url_join(base_url, "/"),
                },
            },
            report_json_ld,
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": "报告索引", "item": url_join(base_url, "reports/")},
                    {"@type": "ListItem", "position": 3, "name": title, "item": canonical},
                ],
            },
        ],
    }
    if not cover and source_title and source_title != title:
        source_label = "原文件名" if new_source_record(item) else "英文标题"
        source_block = f"""
          <h2>{source_label}</h2>
          <p>{html_escape(source_title)}</p>"""
    else:
        source_block = ""
    related_rows = []
    for related in related_items or []:
        related_id = str(related.get("id") or "")
        if not related_id:
            continue
        related_rows.append(
            "<li>"
            f"<a href=\"{html_escape(quote(related_id, safe='') + '.html')}\">{html_escape(item_display_title(related))}</a>"
            f"<span>{html_escape(item_institution(related))} · {html_escape(item_lastmod(related))}</span>"
            "</li>"
        )
    related_block = ""
    if related_rows:
        related_block = (
            "<h2>相关报告</h2>"
            '<ul class="seo-report-index seo-related-reports">'
            + "".join(related_rows)
            + "</ul>"
        )
    text_only_search_guidance = ""
    if text_only:
        text_only_search_guidance = f"""
        <aside class="text-only-search-guidance" aria-label="寻找可下载版本">
          <strong>先搜索同名可下载版本</strong>
          <p>约 90% 的 Text only 报告可在首页按完整标题找到可下载版本，建议继续查看“其他报告”等板块。</p>
          <a class="secondary-button" href="{html_escape(search_href)}"{search_rel}>在首页搜索同名报告</a>
        </aside>"""
    related_search_link = (
        ""
        if text_only
        else f'<a class="secondary-button" href="{html_escape(search_href)}"{search_rel}>检索相关报告</a>'
    )
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>{html_escape(browser_title)}</title>
    <meta name="description" content="{html_escape(description)}">
    <meta name="keywords" content="{html_escape(report_keywords(item))}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical)}">
    <link rel="alternate" type="application/rss+xml" title="{BLOG_PUBLIC_BRAND} 最近报告" href="../feed.xml">
    <meta property="og:type" content="article">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="{html_escape(browser_title)}">
    <meta name="twitter:title" content="{html_escape(browser_title)}">
    <meta property="og:description" content="{html_escape(description)}">
    <meta property="og:url" content="{html_escape(canonical)}">
    <meta property="og:image" content="{html_escape(url_join(base_url, 'assets/social-card.jpg'))}">
    <meta property="og:image:width" content="1200">
    <meta property="og:image:height" content="630">
    <meta property="og:image:alt" content="{BLOG_PUBLIC_BRAND}">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:image" content="{html_escape(url_join(base_url, 'assets/social-card.jpg'))}">
    <link rel="stylesheet" href="../assets/styles.css">
    <script defer src="/api/report-contributor-client.js?v=1"></script>
    <script defer src="../assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="seo-report" data-report-id="{html_escape(str(item.get('id') or ''), quote=True)}" data-report-title="{html_escape(title, quote=True)}" data-source="catalog">
    <header class="topbar">
      <a class="back-link" href="../">返回首页</a>
      <div class="topbar-actions">
        <a class="topbar-link" href="../blog/">Blog</a>
        <a class="brand compact" href="../" aria-label="{BLOG_PUBLIC_BRAND} home">
          <img src="../assets/app-mark.svg" alt="" width="30" height="30">
          <span>{BLOG_PUBLIC_BRAND}</span>
        </a>
      </div>
    </header>
    <main class="shell legal-shell">
      <article class="legal-panel">
        <nav aria-label="面包屑"><a href="../">首页</a> › <a href="./">报告索引</a> › <span aria-current="page">报告详情</span></nav>
        <h1>{html_escape(title)}</h1>
        <p class="subtle">{html_escape(summary_line)}</p>
        <noscript><p>启用 JavaScript 后可<a href="{html_escape(membership_href, quote=True)}" rel="nofollow">填写会员申请表</a>。</p></noscript>{extra_summary}
        {render_report_article_links(source_articles or [], base_url)}
        <h2>报告信息</h2>
        <p>机构：<a href="{html_escape(institution_href)}">{html_escape(institution)}</a></p>
        <p>行业：<a href="{html_escape(topic_href)}">{html_escape(industry)}</a></p>
        <p>收录日期：{html_escape(date_iso or str(item.get("date_folder") or ""))}</p>
        <p>页数：{html_escape(item_page_label(item))}</p>
        <p>状态：{html_escape(item_availability_label(item))}</p>{source_block}
        {text_only_search_guidance}
        <p class="subtle">{BLOG_PUBLIC_BRAND}提供免费的报告元数据与检索入口，不是底层报告的作者或出版方；具体作者、版权和使用条件以原始报告为准。</p>
        <p>
          <a class="primary-link" href="{html_escape(detail_href)}"{entry_flag}>打开报告详情</a>
          {related_search_link}
        </p>{related_block}
      </article>
    </main>
    <footer class="legal-footer">
      <a href="../blog/">Blog</a>
      <a href="./">报告索引</a>
      <a href="../about.html">关于{BLOG_PUBLIC_BRAND}</a>
      <a href="../terms.html">Terms of Service</a>
      <a href="../privacy.html">Privacy Policy</a>
      <a href="{html_escape(access_href, quote=True)}">申请报告访问</a>
    </footer>
    <script src="../assets/contact.js"></script>
    <script src="../assets/analytics.js"></script>
  </body>
</html>
"""


def render_reports_index(
    catalog: dict[str, Any],
    base_url: str,
    generated_date: str,
    page_number: int = 1,
    page_size: int = REPORT_INDEX_PAGE_SIZE,
    known_institution_groups: list[tuple[dict[str, Any], list[dict[str, Any]]]] | None = None,
    comparison_year: int | None = None,
) -> str:
    items = [item for item in catalog.get("items", []) if item.get("id")]
    sorted_items = sorted(
        items,
        key=lambda row: (
            item_lastmod(row),
            normalize_search_text(item_display_title(row)),
        ),
        reverse=True,
    )
    total_pages = page_count(len(sorted_items), page_size)
    page_number = max(1, min(page_number, total_pages))
    start = (page_number - 1) * page_size
    page_items = sorted_items[start:start + page_size]
    canonical = url_join(base_url, collection_page_path("reports", page_number))
    lastmod = hub_page_lastmod(items)
    page_suffix = "" if page_number == 1 else f" · 第 {page_number} 页"
    rows = []
    for item in page_items:
        href = f"{quote(str(item.get('id')), safe='')}.html"
        date_iso = item_listing_date(item)
        rows.append(
            "<li>"
            f"<a href=\"{html_escape(href)}\">{html_escape(item_display_title(item))}</a>"
            f"<span>{html_escape(item_institution(item))} · {html_escape(date_iso or str(item.get('date_folder') or ''))} · {html_escape(item_industry(item))}</span>"
            "</li>"
        )
    description = (
        f"{BLOG_PUBLIC_BRAND}中文金融研报索引，覆盖投行研报、宏观策略、行业分析、"
        "公司研究、财报、招股书和国际智库报告，支持中英文机构、公司、ticker 和主题发现。"
    )
    discovery_groups = list(known_institution_groups or institution_hub_groups(items, generated_date))
    discovery_groups.sort(
        key=lambda group: (group[0]["slug"] != "bernstein", -len(group[1]), str(group[0]["slug"]))
    )
    discovery_links = [
        f'<a href="institutions/{definition["slug"]}/">{html_escape(str(definition["name_zh"]))}研报</a>'
        for definition, _group_items in discovery_groups[:6]
    ]
    discovery_links.append('<a href="topics.html">按机构与研究主题浏览</a>')
    if page_number == 1 and comparison_year:
        discovery_links.append(f'<a href="/cn/#editions">{comparison_year} 年研报原题对照</a>')
    discovery_nav = " · ".join(discovery_links)
    collection_json_ld = {
        "@type": "CollectionPage",
        "@id": f"{canonical}#collection",
        "name": f"{BLOG_PUBLIC_BRAND} 报告索引{page_suffix}",
        "description": description,
        "url": canonical,
        "dateModified": lastmod,
        "inLanguage": "zh-Hans",
        "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
    }
    item_list = {
        "@type": "ItemList",
        "name": f"金融研报索引第 {page_number} 页",
        "numberOfItems": len(page_items),
        "itemListOrder": "https://schema.org/ItemListOrderDescending",
        "itemListElement": [
            {
                "@type": "ListItem",
                "position": start + index,
                "name": item_display_title(item),
                "url": url_join(base_url, report_seo_path(str(item.get("id")))),
            }
            for index, item in enumerate(page_items, start=1)
        ],
    }
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            collection_json_ld,
            item_list,
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": "报告索引", "item": canonical},
                ],
            },
        ],
    }
    pagination = render_collection_pagination(page_number, total_pages, "报告索引分页")
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>金融研报索引{page_suffix} | {BLOG_PUBLIC_BRAND}</title>
    <meta name="description" content="{html_escape(description)}">
    <meta name="keywords" content="金融研报,金融研報,投行研报,投資銀行研報,中文研报检索,股票研究,總體經濟研究,Chinese financial research,investment bank research,equity research,macro research">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical)}">
    <link rel="alternate" type="application/rss+xml" title="{BLOG_PUBLIC_BRAND} 最近报告" href="../feed.xml">
    <meta property="og:type" content="website">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="金融研报索引{page_suffix} | {BLOG_PUBLIC_BRAND}">
    <meta property="og:description" content="{html_escape(description)}">
    <meta property="og:url" content="{html_escape(canonical)}">
    <link rel="stylesheet" href="../assets/styles.css">
    <script defer src="../assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="report-index">
    <header class="topbar">
      <a class="back-link" href="../">返回首页</a>
      <div class="topbar-actions">
        <a class="topbar-link" href="../blog/">Blog</a>
        <a class="brand compact" href="../" aria-label="{BLOG_PUBLIC_BRAND} home">
          <img src="../assets/app-mark.svg" alt="" width="30" height="30">
          <span>{BLOG_PUBLIC_BRAND}</span>
        </a>
      </div>
    </header>
    <main class="shell legal-shell">
      <section class="legal-panel">
        <nav aria-label="面包屑"><a href="../">首页</a> › <span aria-current="page">报告索引</span></nav>
        <h1>金融研报索引{page_suffix}</h1>
        <p class="subtle">{html_escape(description)}</p>
        <p>{discovery_nav} · <a href="/cn/">投行研报与中文解读</a> · <a href="../about.html">了解索引方法</a></p>
        <p class="subtle">已更新：{html_escape(generated_date)} · 共 {len(items)} 篇 · 第 {page_number}/{total_pages} 页</p>
        {pagination}
        <ul class="seo-report-index">
          {"".join(rows)}
        </ul>
        {pagination}
      </section>
    </main>
    <footer class="legal-footer">
      <a href="../">首页检索</a>
      <a href="../blog/">Blog</a>
      <a href="topics.html">机构与主题</a>
      <a href="../feed.xml">最近报告 RSS</a>
      <a href="../about.html">关于{BLOG_PUBLIC_BRAND}</a>
      <a href="../terms.html">Terms of Service</a>
      <a href="../privacy.html">Privacy Policy</a>
      <a href="../?request=membership">申请加入会员</a>
    </footer>
    <script src="../assets/contact.js"></script>
    <script src="../assets/analytics.js"></script>
  </body>
</html>
"""


def report_aggregation_groups(
    items: list[dict[str, Any]],
    value_getter: Any,
    minimum_size: int = 3,
    limit: int = 36,
) -> list[tuple[str, list[dict[str, Any]]]]:
    buckets: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for item in items:
        label = compact_space(str(value_getter(item) or ""))
        key = normalize_search_text(label)
        if not label or not key:
            continue
        if key not in buckets:
            buckets[key] = (label, [])
        buckets[key][1].append(item)
    rows = [row for row in buckets.values() if len(row[1]) >= minimum_size]
    rows.sort(key=lambda row: (-len(row[1]), normalize_search_text(row[0])))
    return rows[:limit] if limit > 0 else rows


def sorted_hub_items(items: list[dict[str, Any]], generated_date: str) -> list[dict[str, Any]]:
    return sorted(
        items,
        key=lambda item: (item_lastmod(item, generated_date), sort_date_value(str(item.get("date_folder") or ""))),
        reverse=True,
    )


def institution_hub_groups(
    items: list[dict[str, Any]],
    generated_date: str,
) -> list[tuple[dict[str, Any], list[dict[str, Any]]]]:
    definitions = {str(definition["slug"]): definition for definition in INSTITUTION_HUBS}
    buckets: dict[str, list[dict[str, Any]]] = {slug: [] for slug in definitions}
    for item in items:
        definition = institution_hub_for_item(item)
        if definition:
            buckets[str(definition["slug"])].append(item)
    populated = [
        (definitions[slug], sorted_hub_items(group_items, generated_date))
        for slug, group_items in buckets.items()
        if group_items
    ]
    populated.sort(key=lambda group: (-len(group[1]), str(group[0]["slug"])))
    return populated


def topic_hub_groups(
    items: list[dict[str, Any]],
    generated_date: str,
) -> list[tuple[dict[str, str], list[dict[str, Any]]]]:
    definitions = {definition["slug"]: definition for definition in TOPIC_HUBS}
    buckets: dict[str, list[dict[str, Any]]] = {slug: [] for slug in definitions}
    for item in items:
        definition = topic_hub_for_label(item_industry(item))
        if definition:
            buckets[definition["slug"]].append(item)
    populated = [
        (definitions[slug], sorted_hub_items(group_items, generated_date))
        for slug, group_items in buckets.items()
        if group_items
    ]
    populated.sort(key=lambda group: (-len(group[1]), group[0]["slug"]))
    return populated


def blog_article_text(article: dict[str, Any]) -> str:
    return " ".join([
        str(article.get("title") or ""),
        str(article.get("digest") or ""),
        str(article.get("content") or ""),
    ])


def render_related_article_block(
    articles: list[dict[str, Any]],
    base_url: str,
    heading: str,
) -> str:
    article_rows = []
    for article in articles[:24]:
        article_url = url_join(base_url, "blog/" + str(article["slug"]) + ".html")
        article_rows.append(
            "<li>"
            f'<a href="{html_escape(article_url, quote=True)}">{html_escape(blog_public_title(str(article.get("title") or "")))}</a>'
            f'<span>{html_escape(str(article.get("date") or ""))}</span>'
            "</li>"
        )
    if not article_rows:
        return ""
    return (
        f"<h2>{html_escape(heading)}</h2>"
        '<ul class="seo-report-index">' + "".join(article_rows) + "</ul>"
    )


def institution_hub_related_articles(
    definition: dict[str, Any],
    blog_articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [article for article in blog_articles if definition["slug"] in (
        article["_discovery_institutions"] if "_discovery_institutions" in article else
        [row["slug"] for row in blog_related_institution_hubs(
            str(article.get("title") or ""), str(article.get("digest") or ""), "",
        )]
    )]

def topic_hub_related_articles(
    definition: dict[str, str],
    blog_articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [article for article in blog_articles
            if definition["label"] in (article["_discovery_topics"] if "_discovery_topics" in article else editorial_topic_labels(
                str(article.get("title") or ""), str(article.get("digest") or ""), SEO_INDUSTRY_RULES,
            ))]

def render_institution_hub(
    definition: dict[str, Any],
    institution_items: list[dict[str, Any]],
    blog_articles: list[dict[str, Any]],
    base_url: str,
    generated_date: str,
    page_number: int = 1,
    page_size: int = HUB_INDEX_PAGE_SIZE,
) -> str:
    total_pages = page_count(len(institution_items), page_size)
    page_number = max(1, min(page_number, total_pages))
    canonical = url_join(base_url, collection_page_path(institution_hub_path(definition), page_number))
    page_suffix = "" if page_number == 1 else f" · 第 {page_number} 页"
    pagination = render_collection_pagination(page_number, total_pages, "专题报告分页")
    institution_items = sorted_hub_items(institution_items, generated_date)
    start = (page_number - 1) * page_size
    latest_items = institution_items[start:start + page_size]
    topic_groups = report_aggregation_groups(institution_items, item_industry, minimum_size=1, limit=16)
    related_articles = institution_hub_related_articles(definition, blog_articles)
    lastmod = hub_page_lastmod(institution_items, related_articles if page_number == 1 else [])
    is_bernstein = definition["slug"] == "bernstein"
    name = str(definition["name"])
    name_zh = str(definition["name_zh"])
    heading = f"{name_zh}研报（{name}）"
    collection_name = f"{heading}中文索引"
    page_title = f"{heading}｜最新报告与中文索引 | {BLOG_PUBLIC_BRAND}"
    if is_bernstein:
        # Preserve the successful Bernstein search-intent treatment verbatim.
        heading = "伯恩斯坦研报（Bernstein Research）"
        collection_name = "伯恩斯坦研报（Bernstein Research）中文索引"
        page_title = f"伯恩斯坦研报（Bernstein Research）｜最新报告与中文索引 | {BLOG_PUBLIC_BRAND}"
    report_rows = [
        "<li>"
        f'<a href="{html_escape(url_join(base_url, report_seo_path(str(item.get("id")))), quote=True)}">{html_escape(item_display_title(item))}</a>'
        f'<span>{html_escape(item_lastmod(item, generated_date))} · {html_escape(item_industry(item))}</span>'
        "</li>"
        for item in latest_items
    ]
    topic_rows = []
    for label, group_items in topic_groups:
        topic_definition = topic_hub_for_label(label)
        query_url = (
            url_join(base_url, topic_hub_path(topic_definition))
            if topic_definition
            else url_join(base_url, "/?q=" + quote(f"{name_zh} {label}"))
        )
        topic_rows.append(
            "<li>"
            f'<a href="{html_escape(query_url, quote=True)}">{html_escape(label)}</a>'
            f'<span>{len(group_items)} 篇</span>'
            "</li>"
        )
    article_block = render_related_article_block(
        related_articles,
        base_url,
        f"{name_zh}相关中文文章",
    )
    description = (
        f"{BLOG_PUBLIC_BRAND}{heading}中文索引，"
        f"汇总当前目录中的 {len(institution_items)} 篇公开报告元数据、研究主题、最新报告与相关中文文章。"
    )
    alternate_names = list(dict.fromkeys((name_zh, *definition["aliases"])))
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "CollectionPage",
                "@id": f"{canonical}#collection",
                "name": collection_name,
                "description": description,
                "url": canonical,
                "dateModified": lastmod,
                "inLanguage": "zh-Hans",
                "about": {
                    "@type": "Organization",
                    "@id": f"{url_join(base_url, institution_hub_path(definition))}#organization",
                    "name": name,
                    "alternateName": alternate_names,
                },
                "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
                "mainEntity": {"@id": f"{canonical}#reports"},
            },
            {
                "@type": "ItemList",
                "@id": f"{canonical}#reports",
                "name": f"最新{name_zh}研报",
                "numberOfItems": len(latest_items),
                "itemListOrder": "https://schema.org/ItemListOrderDescending",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": index,
                        "name": item_display_title(item),
                        "url": url_join(base_url, report_seo_path(str(item.get("id")))),
                    }
                    for index, item in enumerate(latest_items, start=1)
                ],
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": "报告索引", "item": url_join(base_url, "reports/")},
                    {"@type": "ListItem", "position": 3, "name": f"{name_zh}研报", "item": canonical},
                ],
            },
        ],
    }
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>{html_escape(page_title + page_suffix)}</title>
    <meta name="description" content="{html_escape(description, quote=True)}">
    <meta name="keywords" content="{html_escape(','.join([f'{name_zh}研报', f'{name}研报', name, name_zh, *definition['aliases'], '投行研报', '股票研究', '行业研究', '中文研报']), quote=True)}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical, quote=True)}">
    <meta property="og:type" content="website">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="{html_escape(collection_name, quote=True)}">
    <meta property="og:description" content="{html_escape(description, quote=True)}">
    <meta property="og:url" content="{html_escape(canonical, quote=True)}">
    <link rel="stylesheet" href="../../../assets/styles.css">
    <script defer src="../../../assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="{'bernstein-research' if is_bernstein else 'institution-research'}">
    <header class="topbar">
      <a class="back-link" href="../../">返回报告索引</a>
      <a class="brand compact" href="../../../" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="../../../assets/app-mark.svg" alt="" width="30" height="30"><span>{BLOG_PUBLIC_BRAND}</span>
      </a>
    </header>
    <main class="shell legal-shell">
      <article class="legal-panel">
        <nav aria-label="面包屑"><a href="../../../">首页</a> › <a href="../../">报告索引</a> › <span aria-current="page">{html_escape(name_zh)}研报</span></nav>
        <h1>{html_escape(heading + page_suffix)}</h1>
        <p>{html_escape(description)}</p>
        <p class="subtle">别名：{html_escape('、'.join(str(alias) for alias in alternate_names))}。篇数与更新时间来自当前公开目录，每次发布自动重算。</p>
        <p><a class="primary-link" href="../../../?q={quote(name_zh)}">检索全部{html_escape(name_zh)}报告</a> <a class="secondary-button" href="../../topics.html">浏览全部机构与主题</a></p>
        <h2>{html_escape(name_zh)}研报是什么？</h2>
        <p>本页是研究发现与元数据索引：仅汇总机构字段命中{html_escape(name)}及其别名的公开报告标题、主题、收录日期和可用状态。{BLOG_PUBLIC_BRAND}不是底层报告的作者或出版方，引用时请以每篇报告页标明的原始机构与报告信息为准。</p>
        <h2>常见研究主题</h2>
        <ul class="seo-report-index">{"".join(topic_rows)}</ul>
        <h2>最新{html_escape(name_zh)}研报</h2>
        <p class="subtle">已更新：{html_escape(lastmod)} · 当前共 {len(institution_items)} 篇 · 本页展示第 {start + 1 if latest_items else 0}–{start + len(latest_items)} 篇。</p>
        {pagination}
        <ul class="seo-report-index">{"".join(report_rows)}</ul>
        {pagination}
        {article_block if page_number == 1 else ""}
      </article>
    </main>
    <footer class="legal-footer"><a href="../../../">首页检索</a><a href="../../">报告索引</a><a href="../../../blog/">Blog</a><a href="../../../about.html">关于{BLOG_PUBLIC_BRAND}</a></footer>
    <script src="../../../assets/contact.js"></script><script src="../../../assets/analytics.js"></script>
  </body>
</html>
"""


def render_bernstein_hub(
    items: list[dict[str, Any]],
    blog_articles: list[dict[str, Any]],
    base_url: str,
    generated_date: str,
) -> str:
    definition = next(item for item in INSTITUTION_HUBS if item["slug"] == "bernstein")
    bernstein_items = [item for item in items if institution_hub_for_item(item) == definition]
    return render_institution_hub(definition, bernstein_items, blog_articles, base_url, generated_date)


def render_topic_hub(
    definition: dict[str, str],
    topic_items: list[dict[str, Any]],
    blog_articles: list[dict[str, Any]],
    base_url: str,
    generated_date: str,
    page_number: int = 1,
    page_size: int = HUB_INDEX_PAGE_SIZE,
) -> str:
    total_pages = page_count(len(topic_items), page_size)
    page_number = max(1, min(page_number, total_pages))
    canonical = url_join(base_url, collection_page_path(topic_hub_path(definition), page_number))
    page_suffix = "" if page_number == 1 else f" · 第 {page_number} 页"
    pagination = render_collection_pagination(page_number, total_pages, "专题报告分页")
    topic_items = sorted_hub_items(topic_items, generated_date)
    start = (page_number - 1) * page_size
    latest_items = topic_items[start:start + page_size]
    name = definition["label"]
    name_zh = definition["name_zh"]
    heading = f"{name_zh}研报（{name}）"
    description = (
        f"{BLOG_PUBLIC_BRAND}{heading}中文索引，汇总当前目录中的 {len(topic_items)} 篇"
        "公开报告元数据、研究机构、收录日期、可用状态与相关中文文章。"
    )
    report_rows = [
        "<li>"
        f'<a href="{html_escape(url_join(base_url, report_seo_path(str(item.get("id")))), quote=True)}">{html_escape(item_display_title(item))}</a>'
        f'<span>{html_escape(item_lastmod(item, generated_date))} · {html_escape(item_institution(item))}</span>'
        "</li>"
        for item in latest_items
    ]
    related_articles = topic_hub_related_articles(definition, blog_articles)
    lastmod = hub_page_lastmod(topic_items, related_articles if page_number == 1 else [])
    article_block = render_related_article_block(related_articles, base_url, f"{name_zh}相关中文文章")
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "CollectionPage",
                "@id": f"{canonical}#collection",
                "name": f"{heading}中文索引",
                "description": description,
                "url": canonical,
                "dateModified": lastmod,
                "inLanguage": "zh-Hans",
                "about": {
                    "@type": "Thing",
                    "@id": f"{url_join(base_url, topic_hub_path(definition))}#topic",
                    "name": name,
                    "alternateName": name_zh,
                    "url": url_join(base_url, topic_hub_path(definition)),
                },
                "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
                "mainEntity": {"@id": f"{canonical}#reports"},
            },
            {
                "@type": "ItemList",
                "@id": f"{canonical}#reports",
                "name": f"最新{name_zh}研报",
                "numberOfItems": len(latest_items),
                "itemListOrder": "https://schema.org/ItemListOrderDescending",
                "itemListElement": [
                    {
                        "@type": "ListItem",
                        "position": index,
                        "name": item_display_title(item),
                        "url": url_join(base_url, report_seo_path(str(item.get("id")))),
                    }
                    for index, item in enumerate(latest_items, start=1)
                ],
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": "报告索引", "item": url_join(base_url, "reports/")},
                    {"@type": "ListItem", "position": 3, "name": name_zh, "item": canonical},
                ],
            },
        ],
    }
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>{html_escape(heading + page_suffix)}｜最新研究索引 | {BLOG_PUBLIC_BRAND}</title>
    <meta name="description" content="{html_escape(description, quote=True)}">
    <meta name="keywords" content="{html_escape(definition['keywords'], quote=True)}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical, quote=True)}">
    <meta property="og:type" content="website">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="{html_escape(heading, quote=True)}中文索引">
    <meta property="og:description" content="{html_escape(description, quote=True)}">
    <meta property="og:url" content="{html_escape(canonical, quote=True)}">
    <link rel="stylesheet" href="../../../assets/styles.css">
    <script defer src="../../../assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="topic-research">
    <header class="topbar">
      <a class="back-link" href="../../topics.html">返回机构与主题</a>
      <a class="brand compact" href="../../../" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="../../../assets/app-mark.svg" alt="" width="30" height="30"><span>{BLOG_PUBLIC_BRAND}</span>
      </a>
    </header>
    <main class="shell legal-shell">
      <article class="legal-panel">
        <nav aria-label="面包屑"><a href="../../../">首页</a> › <a href="../../">报告索引</a> › <span aria-current="page">{html_escape(name_zh)}</span></nav>
        <h1>{html_escape(heading + page_suffix)}</h1>
        <p>{html_escape(description)}</p>
        <p><a class="primary-link" href="../../../?q={quote(name_zh)}">检索全部{html_escape(name_zh)}报告</a> <a class="secondary-button" href="../../topics.html">浏览全部机构与主题</a></p>
        <h2>元数据索引说明</h2>
        <p>本页仅索引被归类为 {html_escape(name)} 的公开报告标题、机构、收录日期和可用状态。{BLOG_PUBLIC_BRAND}不是底层报告的作者或出版方，引用时请以每篇报告页标明的原始机构与报告信息为准。</p>
        <h2>最新{html_escape(name_zh)}研报</h2>
        <p class="subtle">已更新：{html_escape(lastmod)} · 当前共 {len(topic_items)} 篇 · 本页展示第 {start + 1 if latest_items else 0}–{start + len(latest_items)} 篇。</p>
        {pagination}
        <ul class="seo-report-index">{"".join(report_rows)}</ul>
        {pagination}
        {article_block if page_number == 1 else ""}
      </article>
    </main>
    <footer class="legal-footer"><a href="../../../">首页检索</a><a href="../../">报告索引</a><a href="../../../blog/">Blog</a><a href="../../../about.html">关于{BLOG_PUBLIC_BRAND}</a></footer>
    <script src="../../../assets/contact.js"></script><script src="../../../assets/analytics.js"></script>
  </body>
</html>
"""


def render_report_topic_hub(items: list[dict[str, Any]], base_url: str, generated_date: str) -> str:
    canonical = url_join(base_url, "reports/topics.html")
    lastmod = hub_page_lastmod(items)
    # Every report detail links to one institution and one topic anchor. Keep
    # even one-report groups so those crawlable internal links always land on
    # a real section instead of a fragment that was filtered out.
    institutions = report_aggregation_groups(items, item_institution, minimum_size=1, limit=0)
    topics = report_aggregation_groups(items, item_industry, minimum_size=1, limit=0)

    def render_groups(groups: list[tuple[str, list[dict[str, Any]]]], prefix: str) -> str:
        blocks: list[str] = []
        for label, group_items in groups:
            anchor = stable_section_anchor(prefix, label)
            if prefix == "institution":
                definition = institution_hub_for_values(label)
                hub_href = f"institutions/{definition['slug']}/" if definition else ""
            else:
                definition = topic_hub_for_label(label)
                hub_href = f"topics/{definition['slug']}/" if definition else ""
            heading = (
                f'<a href="{html_escape(hub_href, quote=True)}">{html_escape(label)}</a>'
                if hub_href else html_escape(label)
            )
            links = []
            for item in group_items[:6]:
                links.append(
                    "<li>"
                    f'<a href="{html_escape(quote(str(item.get("id")), safe="") + ".html")}">{html_escape(item_display_title(item))}</a>'
                    f'<span>{html_escape(item_lastmod(item, generated_date))}</span>'
                    "</li>"
                )
            blocks.append(
                f'<section id="{anchor}">'
                f'<h2>{heading}</h2>'
                f'<p class="subtle">收录 {len(group_items)} 篇；以下为最近更新的公开元数据记录。</p>'
                f'<ul class="seo-report-index">{"".join(links)}</ul>'
                '</section>'
            )
        return "".join(blocks)

    deep_links = [
        f'<li><a href="institutions/{definition["slug"]}/">{html_escape(institution_display_name(definition))}研报</a><span>{len(group_items)} 篇</span></li>'
        for definition, group_items in institution_hub_groups(items, generated_date)
    ]
    deep_links.extend(
        f'<li><a href="topics/{definition["slug"]}/">{html_escape(definition["name_zh"])}研报</a><span>{len(group_items)} 篇</span></li>'
        for definition, group_items in topic_hub_groups(items, generated_date)
    )

    groups_for_schema = [
        *({"@type": "Organization", "name": label} for label, _items in institutions),
        *({"@type": "Thing", "name": label} for label, _items in topics),
    ]
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "CollectionPage",
                "@id": f"{canonical}#collection",
                "name": f"投行研报机构与主题导航 | {BLOG_PUBLIC_BRAND}",
                "description": "按研究机构与金融主题浏览中英文投行研报元数据。",
                "url": canonical,
                "dateModified": lastmod,
                "inLanguage": "zh-Hans",
                "about": groups_for_schema,
                "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": "报告索引", "item": url_join(base_url, "reports/")},
                    {"@type": "ListItem", "position": 3, "name": "机构与主题", "item": canonical},
                ],
            },
        ],
    }
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>投行研报机构与主题导航 | {BLOG_PUBLIC_BRAND}</title>
    <meta name="description" content="按高盛、摩根大通、摩根士丹利等研究机构，以及宏观、行业、公司和财报主题浏览中英文金融研报元数据。">
    <meta name="keywords" content="高盛研报,摩根大通研报,投行研报,投資銀行研報,金融研報,行业研究,股票研究,investment bank research,equity research,Chinese financial research">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical)}">
    <link rel="stylesheet" href="../assets/styles.css">
    <script defer src="../assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="report-topics">
    <header class="topbar">
      <a class="back-link" href="./">返回报告索引</a>
      <a class="brand compact" href="../" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="../assets/app-mark.svg" alt="" width="30" height="30"><span>{BLOG_PUBLIC_BRAND}</span>
      </a>
    </header>
    <main class="shell legal-shell">
      <article class="legal-panel">
        <nav aria-label="面包屑"><a href="../">首页</a> › <a href="./">报告索引</a> › <span aria-current="page">机构与主题</span></nav>
        <h1>投行研报机构与主题导航</h1>
        <p>{BLOG_PUBLIC_BRAND}按机构与主题汇总金融研报元数据，便于全球中文用户用简体中文、繁體中文、英文机构名、公司名或 ticker 发现相关研究。</p>
        <h2>可索引专题页</h2>
        <ul class="seo-report-index">{"".join(deep_links)}</ul>
        <p class="subtle">本页的篇数和最近记录源于当前公开报告索引，每次发布都会重新计算；它们不代表投资建议。</p>
        <h2>研究机构 / Research institutions</h2>
        {render_groups(institutions, "institution")}
        <h2>研究主题 / Research topics</h2>
        {render_groups(topics, "topic")}
      </article>
    </main>
    <footer class="legal-footer">
      <a href="./">报告索引</a><a href="../blog/">Blog</a><a href="../about.html">关于{BLOG_PUBLIC_BRAND}</a>
    </footer>
    <script src="../assets/contact.js"></script><script src="../assets/analytics.js"></script>
  </body>
</html>
"""


def render_about_page(base_url: str, generated_date: str) -> str:
    canonical = url_join(base_url, "about.html")
    home = url_join(base_url, "/")
    aliases = site_aliases(base_url, BLOG_PUBLIC_BRAND)
    naming = "、".join(html_escape(name) for name in aliases)
    identity = f'<p>{naming} 是{BLOG_PUBLIC_BRAND}的常用名称。可以从<a href="/cn/">投行研报与中文解读</a>查找原始报告和对应分析。</p>' if aliases else ""
    description = (
        f"{BLOG_PUBLIC_BRAND}是面向全球中文用户的金融研报检索与元数据索引，"
        "提供中英文标题、研究机构、主题、收录日期、页数和可用状态。"
    )
    organization = {
        "@type": "Organization",
        "@id": f"{home}#organization",
        "name": BLOG_PUBLIC_BRAND,
        "url": home,
        "logo": url_join(base_url, "assets/app-mark.svg"),
        "description": description,
        "alternateName": aliases,
    }
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            organization,
            {
                "@type": "WebSite",
                "@id": f"{home}#website",
                "name": BLOG_PUBLIC_BRAND,
                "url": home,
                "alternateName": aliases,
                "inLanguage": "zh-Hans",
                "publisher": {"@id": f"{home}#organization"},
            },
            {
                "@type": "AboutPage",
                "@id": f"{canonical}#webpage",
                "name": f"关于{BLOG_PUBLIC_BRAND}",
                "description": description,
                "url": canonical,
                "dateModified": generated_date,
                "inLanguage": "zh-Hans",
                "mainEntity": {"@id": f"{home}#organization"},
                "isPartOf": {"@id": f"{home}#website"},
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": home},
                    {"@type": "ListItem", "position": 2, "name": f"关于{BLOG_PUBLIC_BRAND}", "item": canonical},
                ],
            },
        ],
    }
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>关于{BLOG_PUBLIC_BRAND} | 中文金融研报检索</title>
    <meta name="description" content="{html_escape(description)}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical)}">
    <link rel="stylesheet" href="assets/styles.css">
    <script defer src="assets/site-runtime.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body data-page="about">
    <header class="topbar">
      <a class="back-link" href="./">返回首页</a>
      <a class="brand compact" href="./" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="assets/app-mark.svg" alt="" width="30" height="30"><span>{BLOG_PUBLIC_BRAND}</span>
      </a>
    </header>
    <main class="shell legal-shell">
      <article class="legal-panel">
        <nav aria-label="面包屑"><a href="./">首页</a> › <span aria-current="page">关于{BLOG_PUBLIC_BRAND}</span></nav>
        <h1>关于{BLOG_PUBLIC_BRAND}</h1>
        <p>{html_escape(description)}</p>
        {identity}
        <p lang="en">KC桌面 is a Chinese-language discovery index for investment bank research, equity research, macro research, industry reports, company research, earnings, prospectuses and international think-tank publications.</p>
        <h2>索引内容</h2>
        <p>每条公开索引页展示报告中英文标题、机构、主题、收录日期、页数、可用状态和相关报告。索引根据最新目录重建，页面中的更新日期反映元数据最近变更时间。</p>
        <h2>全球中文检索</h2>
        <p>网站支持简体中文、繁體中文和英文机构名、公司名、ticker。常见检索意图包括金融研报、金融研報、投行研报、投資銀行研報、股票研究、總體經濟研究，以及 investment bank research、equity research 和 macro research。</p>
        <h2>引用与来源边界</h2>
        <p>引用索引信息时，请使用报告静态详情页的 canonical URL，并将底层报告归属于页面标明的原始研究机构。{BLOG_PUBLIC_BRAND}不冒充底层报告的作者或出版方，不编造作者、版权、目标价或投资建议。</p>
        <h2>翻译、解读与纠错</h2>
        <p>中文标题在展示时核对原始标题中的来源机构；英文原题保留供核验。收录日期与原报告发布日期分别标注，未确认的发布日期不作推断。</p>
        <p>中文解读与底层研究报告分别呈现。解读摘要沿用已发布文章内容；KC评论属于本站解读，不代表原机构观点。来源链接以明确的报告标识或唯一匹配的原始报告名称建立，无法唯一匹配时不自动关联。</p>
        <p>发现标题、来源或数据口径问题，可通过<a href="./?request=support">联系入口提交纠错</a>，并附上文章或报告页面及具体问题。</p>
        <h2>发现方式</h2>
        <p><a href="reports/">浏览金融研报索引</a> · <a href="reports/topics.html">按机构与主题浏览</a> · <a href="blog/">阅读每日研究文章</a> · <a href="charts">检索研报图表</a></p>
        <h2>联系</h2>
        <p><a class="primary-link" href="./?request=membership">申请加入会员或联系KC桌面</a></p>
      </article>
    </main>
    <footer class="legal-footer"><a href="./">首页检索</a><a href="reports/">报告索引</a><a href="blog/">Blog</a><a href="privacy.html">Privacy Policy</a></footer>
    <script src="assets/contact.js"></script><script src="assets/analytics.js"></script>
  </body>
</html>
"""


def sitemap_url(loc: str, lastmod: str = "", priority: str = "") -> str:
    pieces = ["  <url>", f"    <loc>{xml_escape(loc)}</loc>"]
    if lastmod:
        pieces.append(f"    <lastmod>{xml_escape(lastmod)}</lastmod>")
    if priority:
        pieces.append(f"    <priority>{xml_escape(priority)}</priority>")
    pieces.append("  </url>")
    return "\n".join(pieces)


def public_page_last_updated(path: Path) -> str:
    """Parse a human-maintained Last updated date for truthful sitemap metadata."""
    try:
        page = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r"Last updated:\s*([^<\r\n]+)", page, flags=re.I)
    if not match:
        return ""
    value = compact_space(html_unescape(match.group(1)))
    for pattern in ("%B %d, %Y", "%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    return ""


def policy_page_lastmod(output: Path, filename: str) -> str:
    candidates = [
        output / filename,
        Path(__file__).resolve().parents[1] / "portal_suite" / "site_src" / filename,
    ]
    return next((value for path in candidates if (value := public_page_last_updated(path))), "")


def write_urlset(path: Path, rows: list[str]) -> None:
    write_text(
        path,
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n"
        + "\n".join(rows)
        + "\n</urlset>\n",
    )


def build_related_reports(items: list[dict[str, Any]], limit: int = 6) -> dict[str, list[dict[str, Any]]]:
    # These fields do not change between comparisons. Key by object identity so
    # distinct records sharing a report ID retain the original stable ordering.
    facts = {
        id(item): (
            normalize_search_text(item_institution(item)),
            normalize_search_text(item_industry(item)),
            sort_date_value(str(item.get("date_folder") or "")),
            item_lastmod(item),
            int(bool(item.get("available") and not item.get("pdf_archived"))),
        )
        for item in items
    }
    entities = {id(item): research_entities(" ".join(str(item.get(key) or "")
                for key in ("title", "title_zh", "filename"))) for item in items}
    sorted_items = sorted(
        items,
        key=lambda item: (facts[id(item)][3], facts[id(item)][2]),
        reverse=True,
    )
    institution_buckets: dict[str, list[dict[str, Any]]] = {}
    industry_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in sorted_items:
        institution_key, industry_key, _, _, _ = facts[id(item)]
        institution_buckets.setdefault(institution_key, []).append(item)
        industry_buckets.setdefault(industry_key, []).append(item)

    company_buckets: dict[str, list[dict[str, Any]]] = {}
    fine_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in sorted_items:
        companies, fine_topics = entities[id(item)]
        for key in sorted(companies):
            company_buckets.setdefault(key, []).append(item)
        for key in sorted(fine_topics):
            fine_buckets.setdefault(key, []).append(item)

    related: dict[str, list[dict[str, Any]]] = {}
    for item in sorted_items:
        report_id = str(item.get("id") or "")
        candidates: dict[str, dict[str, Any]] = {}
        institution_key, industry_key, _, _, _ = facts[id(item)]
        for candidate in institution_buckets.get(institution_key, [])[:40]:
            candidate_id = str(candidate.get("id") or "")
            if candidate_id and candidate_id != report_id:
                candidates[candidate_id] = candidate
        for candidate in industry_buckets.get(industry_key, [])[:40]:
            candidate_id = str(candidate.get("id") or "")
            if candidate_id and candidate_id != report_id:
                candidates[candidate_id] = candidate

        companies, fine_topics = entities[id(item)]
        for buckets, keys in ((company_buckets, companies), (fine_buckets, fine_topics)):
            for key in sorted(keys):
                for candidate in buckets.get(key, [])[:100]:
                    candidate_id = str(candidate.get("id") or "")
                    if candidate_id and candidate_id != report_id:
                        candidates[candidate_id] = candidate

        def relation_key(candidate: dict[str, Any]) -> tuple:
            candidate_institution, candidate_industry, candidate_date, candidate_lastmod, score = facts[id(candidate)]
            if candidate_institution == institution_key:
                score += 4
            if candidate_industry == industry_key:
                score += 3
            candidate_companies, candidate_topics = entities[id(candidate)]
            return (len(companies & candidate_companies), len(fine_topics & candidate_topics),
                    score, candidate_date, candidate_lastmod)

        related[report_id] = sorted(candidates.values(), key=relation_key, reverse=True)[:limit]
    return related


def rss_pub_date(value: str) -> str:
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError:
        parsed = datetime.now(timezone.utc)
    return format_datetime(parsed)


def render_report_feed(catalog: dict[str, Any], base_url: str, generated_date: str) -> str:
    snapshot = str(catalog.get("updated_at_bjt") or "")
    build_time = rss_pub_date(generated_date)
    if snapshot.startswith(generated_date + " ") and snapshot.endswith(" +0800"):
        try:
            build_time = format_datetime(datetime.strptime(snapshot, "%Y-%m-%d %H:%M:%S %z"))
        except ValueError:
            pass
    items = sorted(
        [item for item in catalog.get("items", []) if item.get("id")],
        key=lambda item: (discovery_order(item, generated_date, generated_date),
                          sort_date_value(str(item.get("date_folder") or ""))),
        reverse=True,
    )
    items = featured_reports(items, generated_date, RSS_ITEM_LIMIT)
    rows = []
    for item in items:
        canonical = url_join(base_url, report_seo_path(str(item.get("id"))))
        stamp = first_listing(item, generated_date)
        published = (format_datetime(datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S %z"))
                     if stamp else rss_pub_date(item_lastmod(item, generated_date)))
        rows.append(
            "    <item>\n"
            f"      <title>{xml_escape(item_display_title(item))}</title>\n"
            f"      <link>{xml_escape(canonical)}</link>\n"
            f"      <guid isPermaLink=\"true\">{xml_escape(canonical)}</guid>\n"
            f"      <pubDate>{xml_escape(published)}</pubDate>\n"
            f"      <description>{xml_escape(item_meta_description(item))}</description>\n"
            f"      <category>{xml_escape(item_institution(item))}</category>\n"
            f"      <category>{xml_escape(item_industry(item))}</category>\n"
            "    </item>"
        )
    return (
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<rss version=\"2.0\" xmlns:atom=\"http://www.w3.org/2005/Atom\">\n"
        "  <channel>\n"
        f"    <title>{BLOG_PUBLIC_BRAND} 最近报告</title>\n"
        f"    <link>{xml_escape(url_join(base_url, '/'))}</link>\n"
        "    <description>中文金融研报、宏观策略、行业研究和国际智库报告的最近更新。</description>\n"
        "    <language>zh-Hans</language>\n"
        f"    <lastBuildDate>{xml_escape(build_time)}</lastBuildDate>\n"
        f"    <atom:link href=\"{xml_escape(url_join(base_url, 'feed.xml'))}\" rel=\"self\" type=\"application/rss+xml\" />\n"
        + "\n".join(rows)
        + "\n  </channel>\n</rss>\n"
    )


def render_llms_full(
    catalog: dict[str, Any],
    base_url: str,
    blog_articles: list[dict[str, Any]] | None = None,
) -> str:
    all_items = sorted(
        [item for item in catalog.get("items", []) if item.get("id")],
        key=lambda item: (item_lastmod(item), sort_date_value(str(item.get("date_folder") or ""))),
        reverse=True,
    )
    items = all_items[:LLMS_REPORT_LIMIT]
    lines = [
        f"# {BLOG_PUBLIC_BRAND} 公开报告索引",
        f"- 投行研报与简体中文解读 {url_join(base_url, 'cn/')}",
        "",
        "以下是最近更新的中文金融研究报告元数据。报告下载权限与公开索引相互独立。",
        f"{BLOG_PUBLIC_BRAND}仅整理元数据和检索入口；底层报告的作者、出版方和使用条件以原始报告为准。",
        "",
    ]
    for definition, group_items in institution_hub_groups(all_items, ""):
        heading = f"{definition['name_zh']}研报（{definition['name']}）"
        lines.extend([
            f"## {heading}",
            f"- 专题 canonical URL: {url_join(base_url, institution_hub_path(definition))}",
            f"- 当前公开元数据记录: {len(group_items)} 篇",
            f"- 别名: {', '.join(str(alias) for alias in definition['aliases'])}",
            "- 使用边界: 本站是元数据与发现索引，不是底层报告的作者或出版方。",
            "",
        ])
    for definition, group_items in topic_hub_groups(all_items, ""):
        lines.extend([
            f"## {definition['name_zh']}研报（{definition['label']}）",
            f"- 专题 canonical URL: {url_join(base_url, topic_hub_path(definition))}",
            f"- 当前公开元数据记录: {len(group_items)} 篇",
            "- 索引范围: 报告标题、机构、收录日期、可用状态与相关公开文章。",
            "",
        ])
    for item in items:
        source_title = item_source_title(item)
        lines.extend([
            f"## {item_display_title(item)}",
            f"- Canonical URL: {url_join(base_url, report_seo_path(str(item.get('id'))))}",
            f"- 英文/原始标题: {source_title}" if source_title else "- 英文/原始标题: 未提供",
            f"- 机构: {item_institution(item)}",
            f"- 主题: {item_industry(item)}",
            f"- 索引收录日期: {date_folder_to_iso(str(item.get('date_folder') or '')) or '待核验'}",
            f"- 索引更新: {item_lastmod(item)}",
            f"- 页数: {item_page_label(item)}",
            f"- 可用状态: {item_availability_label(item)}",
            f"- 可引用摘要: {report_citable_summary(item)}",
            "",
        ])
    recent_articles = list(blog_articles or [])[:LLMS_BLOG_LIMIT]
    if recent_articles:
        lines.extend(["# 最近研究文章", ""])
        for article in recent_articles:
            article_url = url_join(base_url, f"blog/{article['slug']}.html")
            lines.extend([
                f"## {blog_public_title(str(article.get('title') or ''))}",
                f"- Canonical URL: {article_url}",
                f"- 发布日期: {article.get('date') or ''}",
                f"- 摘要: {blog_public_digest(str(article.get('digest') or ''))}",
                "",
            ])
    return "\n".join(lines)


def parse_blog_date(value: str) -> date | None:
    text = str(value or "")
    if not re.fullmatch(r"\d{6}", text):
        return None
    try:
        year = 2000 + int(text[:2])
        return datetime(year, int(text[2:4]), int(text[4:6])).date()
    except ValueError:
        return None


def parse_blog_start_date(value: str) -> date:
    try:
        return datetime.strptime(str(value or ""), "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError("--blog-start-date must use YYYY-MM-DD") from error


def blog_publication_date(source: str, folder_date: date) -> date:
    """Convert a source folder date to the article's actual publication date."""
    return folder_date + timedelta(days=BLOG_SOURCE_PUBLICATION_DAY_OFFSETS.get(source, 0))


def blog_title_core(value: str) -> str:
    """Return a stable article title without repeated public-brand suffixes."""
    title = compact_space(str(value or ""))
    suffix_pattern = rf"(?:\s*\|\s*{re.escape(BLOG_PUBLIC_BRAND)}\s*)+$"
    return re.sub(suffix_pattern, "", title, flags=re.IGNORECASE).strip(" |　")


def blog_public_title(value: str) -> str:
    """Apply the exact public Blog title suffix once."""
    public_core = re.sub(
        r"(?<![A-Za-z0-9])(?:Portal\s+Suite|KC\s+Desk\s+Notes)(?![A-Za-z0-9])",
        BLOG_PUBLIC_BRAND,
        blog_title_core(value),
        flags=re.IGNORECASE,
    )
    return f"{public_core or '未命名文章'}{BLOG_TITLE_SUFFIX}"


def blog_public_text(value: str) -> str:
    """Normalize legacy neutral editorial labels at the public rendering edge."""
    return re.sub(
        r"(?<![A-Za-z0-9])(?:Portal\s+Suite|KC\s+Desk\s+Notes)(?![A-Za-z0-9])",
        BLOG_PUBLIC_BRAND,
        str(value or ""),
        flags=re.IGNORECASE,
    )


def blog_public_author(value: str) -> str:
    author = compact_space(blog_public_text(value))
    return author or BLOG_PUBLIC_BRAND


def blog_public_digest(value: str) -> str:
    return sentence_excerpt(blog_public_text(value), 300)

def blog_public_keywords(article: dict[str, Any]) -> list[str]:
    values = [
        BLOG_PUBLIC_BRAND,
        "金融研报",
        "金融研報",
        "中文金融研究",
        "Chinese financial research",
        blog_title_core(blog_public_text(str(article.get("title") or ""))),
        *[
            str(origin.get("source_label") or BLOG_SOURCE_LABELS.get(str(origin.get("source") or "")) or "")
            for origin in article.get("origins", [])
        ],
    ]
    seen: set[str] = set()
    output: list[str] = []
    for value in values:
        clean = compact_space(value)
        key = normalize_search_text(clean)
        if clean and key and key not in seen:
            seen.add(key)
            output.append(clean)
    return output[:10]


def blog_seo_description(value: str) -> str:
    """Use complete source sentences, without manufacturing a clipped ending."""
    digest = blog_public_digest(value)
    brand_sentence = f"本文由{BLOG_PUBLIC_BRAND}整理发布。"
    if BLOG_PUBLIC_BRAND in digest:
        return digest
    if not digest:
        return f"{BLOG_PUBLIC_BRAND}每日研究文章与研报存档。"
    prefix = sentence_excerpt(digest, 300 - len(brand_sentence) - 1)
    return f"{prefix} {brand_sentence}" if prefix else brand_sentence

def blog_public_slug(date_value: date | str, fingerprint: str) -> str:
    published = date_value if isinstance(date_value, date) else datetime.strptime(str(date_value), "%Y-%m-%d").date()
    return f"{published.strftime('%Y%m%d')}-{fingerprint[:16]}"


def blog_legacy_slug(date_value: date | str, source: str, fingerprint: str) -> str:
    published = date_value if isinstance(date_value, date) else datetime.strptime(str(date_value), "%Y-%m-%d").date()
    return f"{published.strftime('%Y%m%d')}-{source}-{fingerprint[:16]}"


def sanitize_blog_style(value: str) -> str:
    safe: list[str] = []
    for declaration in str(value or "").split(";"):
        if ":" not in declaration:
            continue
        property_name, property_value = declaration.split(":", 1)
        property_name = property_name.strip().lower()
        property_value = re.sub(r"\s+", " ", property_value).strip()
        lowered = html_unescape(property_value).lower()
        if property_name not in BLOG_STYLE_PROPERTIES or not property_value or len(property_value) > 300:
            continue
        if re.search(r"(?:url\s*\(|expression\s*\(|javascript:|vbscript:|data:|@import|-moz-binding|behavior\s*:|var\s*\()", lowered):
            continue
        if "\\" in property_value or any(ord(char) < 0x20 and char not in "\t\n\r" for char in property_value):
            continue
        numeric_source = re.sub(r"#[0-9a-fA-F]{3,8}\b", "", property_value)
        numeric_values = [float(number) for number in re.findall(r"-?\d+(?:\.\d+)?", numeric_source)]
        if numeric_values and max(abs(number) for number in numeric_values) > 2000:
            continue
        if property_name.startswith(("margin", "padding")) and any(number < 0 for number in numeric_values):
            continue
        if property_name == "font-size" and numeric_values and numeric_values[0] > 96:
            continue
        safe.append(f"{property_name}:{property_value}")
    return ";".join(safe)


def sanitize_blog_url(value: str, *, image: bool = False) -> str:
    text = re.sub(r"[\x00-\x20\x7f]+", "", html_unescape(str(value or ""))).strip()
    if not text:
        return ""
    if text.startswith("//"):
        text = f"https:{text}"
    if not image and text.startswith("#"):
        return text[:500]
    try:
        parsed = urlsplit(text)
    except ValueError:
        return ""
    scheme = parsed.scheme.lower()
    allowed = {"http", "https"} if image else {"http", "https", "mailto"}
    if scheme not in allowed:
        return ""
    if scheme in {"http", "https"} and not parsed.netloc:
        return ""
    if scheme == "http":
        parsed = parsed._replace(scheme="https")
    cleaned = urlunsplit(parsed)
    return cleaned[:3000]


class BlogHTMLSanitizer(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.output: list[str] = []
        self.open_tags: list[str] = []
        self.blocked_tag = ""
        self.blocked_depth = 0

    def _safe_attributes(self, tag: str, attrs: list[tuple[str, str | None]]) -> list[tuple[str, str]]:
        values: dict[str, str] = {}
        for raw_name, raw_value in attrs:
            name = str(raw_name or "").lower()
            if not name or name in values or name.startswith("on"):
                continue
            value = str(raw_value or "")
            if name == "style":
                style = sanitize_blog_style(value)
                if style:
                    values[name] = style
            elif name in {"title", "alt"} and tag in {"a", "img"}:
                values[name] = compact_space(value)[:500]
            elif name == "href" and tag == "a":
                href = sanitize_blog_url(value)
                if href:
                    values[name] = href
            elif name in {"src", "data-src", "data-original", "data-actualsrc"} and tag == "img":
                src = sanitize_blog_url(value, image=True)
                if src and ("src" not in values or name == "src"):
                    values["src"] = src
            elif name in {"colspan", "rowspan"} and tag in {"td", "th"}:
                if value.isdigit() and 1 <= int(value) <= 100:
                    values[name] = value
            elif name in {"width", "height"} and tag == "img":
                if re.fullmatch(r"\d{1,4}(?:\.\d+)?%?", value.strip()):
                    values[name] = value.strip()

        if tag == "img":
            if "src" not in values:
                return []
            values["loading"] = "lazy"
            values["decoding"] = "async"
            values["referrerpolicy"] = "no-referrer"
        elif tag == "a" and values.get("href", "").startswith(("http://", "https://")):
            values["target"] = "_blank"
            values["rel"] = "noopener noreferrer nofollow"
        return list(values.items())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = str(tag or "").lower()
        if self.blocked_tag:
            if tag == self.blocked_tag:
                self.blocked_depth += 1
            return
        if tag in BLOG_DROP_CONTENT_TAGS:
            self.blocked_tag = tag
            self.blocked_depth = 1
            return
        if tag not in BLOG_ALLOWED_TAGS:
            return
        safe_attrs = self._safe_attributes(tag, attrs)
        if tag == "img" and not safe_attrs:
            return
        attributes = "".join(
            f' {html_escape(name, quote=True)}="{html_escape(value, quote=True)}"'
            for name, value in safe_attrs
        )
        self.output.append(f"<{tag}{attributes}>")
        if tag not in BLOG_VOID_TAGS:
            self.open_tags.append(tag)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = str(tag or "").lower()
        self.handle_starttag(normalized, attrs)
        if normalized not in BLOG_VOID_TAGS:
            self.handle_endtag(normalized)

    def handle_endtag(self, tag: str) -> None:
        tag = str(tag or "").lower()
        if self.blocked_tag:
            if tag == self.blocked_tag:
                self.blocked_depth -= 1
                if self.blocked_depth <= 0:
                    self.blocked_tag = ""
                    self.blocked_depth = 0
            return
        if tag not in BLOG_ALLOWED_TAGS or tag in BLOG_VOID_TAGS or tag not in self.open_tags:
            return
        while self.open_tags:
            current = self.open_tags.pop()
            self.output.append(f"</{current}>")
            if current == tag:
                break

    def handle_data(self, data: str) -> None:
        if self.blocked_tag:
            # HTMLParser treats script/style bodies as raw text, so account for a
            # nested opening token before accepting the first closing tag.
            nested_pattern = rf"<\s*{re.escape(self.blocked_tag)}(?:\s|/?>)"
            self.blocked_depth += len(re.findall(nested_pattern, data, flags=re.IGNORECASE))
            return
        if data:
            self.output.append(html_escape(data, quote=False))

    def get_html(self) -> str:
        while self.open_tags:
            self.output.append(f"</{self.open_tags.pop()}>")
        return "".join(self.output).strip()


class BlogTextExtractor(HTMLParser):
    BLOCK_TAGS = {"blockquote", "br", "div", "figcaption", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "p", "section", "tr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if str(tag or "").lower() in self.BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        self.parts.append(data)


def sanitize_blog_html(value: str) -> str:
    sanitizer = BlogHTMLSanitizer()
    sanitizer.feed(str(value or ""))
    sanitizer.close()
    return sanitizer.get_html()


def blog_html_text(value: str) -> str:
    extractor = BlogTextExtractor()
    extractor.feed(str(value or ""))
    extractor.close()
    return compact_space("".join(extractor.parts))


def blog_article_fingerprint(title: str, sanitized_content: str) -> str:
    normalized_title = compact_space(unicodedata.normalize("NFKC", blog_title_core(title))).casefold()
    # WeChat re-uploads inline images on a retry and therefore rewrites their
    # CDN URLs even when the article is otherwise identical. Ignore only the
    # volatile image src value; retain the tag structure, alt text, styles,
    # links and visible text so genuinely different articles remain distinct.
    stable_content = re.sub(
        r'(<img\b[^>]*?\s)src="[^"]*"',
        r'\1src="[wechat-image]"',
        str(sanitized_content or ""),
        flags=re.IGNORECASE,
    )
    normalized_content = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", stable_content)).strip()
    return hashlib.sha256(f"{normalized_title}\0{normalized_content}".encode("utf-8")).hexdigest()


def discover_blog_payloads(drafts_root: Path, start_date: date) -> list[tuple[date, str, Path]]:
    payloads: list[tuple[date, str, Path]] = []
    for source in BLOG_SOURCE_LABELS:
        source_dir = drafts_root / source
        if not source_dir.is_dir() or source_dir.is_symlink():
            continue
        for date_dir in source_dir.iterdir():
            folder_date = parse_blog_date(date_dir.name)
            if folder_date is None or not date_dir.is_dir() or date_dir.is_symlink():
                continue
            date_value = blog_publication_date(source, folder_date)
            if date_value < start_date:
                continue
            for payload_path in date_dir.glob("draft_payload_*.json"):
                if payload_path.is_file() and not payload_path.is_symlink():
                    payloads.append((date_value, source, payload_path))
    if drafts_root.is_dir() and not drafts_root.is_symlink():
        for date_dir in drafts_root.iterdir():
            folder_date = parse_blog_date(date_dir.name)
            if folder_date is None or not date_dir.is_dir() or date_dir.is_symlink():
                continue
            date_value = blog_publication_date("root", folder_date)
            if date_value < start_date:
                continue
            for payload_path in date_dir.glob("draft_payload_*.json"):
                if payload_path.is_file() and not payload_path.is_symlink():
                    payloads.append((date_value, "root", payload_path))
    return sorted(payloads, key=lambda row: (row[0], BLOG_SOURCE_ORDER[row[1]], row[2].name))


def load_blog_draft_articles(drafts_root: Path, start_date: date) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for date_value, source, payload_path in discover_blog_payloads(drafts_root, start_date):
        if payload_path.stat().st_size > BLOG_MAX_PAYLOAD_BYTES:
            raise ValueError(f"Blog payload is too large: {payload_path}")
        try:
            payload = json.loads(payload_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Invalid blog payload: {payload_path}") from error
        articles = payload.get("articles") if isinstance(payload, dict) else None
        if not isinstance(articles, list):
            raise ValueError(f"Blog payload must contain an articles list: {payload_path}")
        source_reports = payload.get("source_reports", [{} for _ in articles])
        if (not isinstance(source_reports, list) or len(source_reports) != len(articles)
                or any(not isinstance(row, dict) for row in source_reports)):
            raise ValueError(f"Blog source metadata must align with articles: {payload_path}")
        try:
            relative_payload = payload_path.relative_to(drafts_root).as_posix()
        except ValueError:
            relative_payload = payload_path.name

        for article_index, raw_article in enumerate(articles, start=1):
            if not isinstance(raw_article, dict):
                raise ValueError(f"Blog article {article_index} must be an object: {payload_path}")
            provenance = source_reports[article_index - 1]
            source_name = compact_space(str(provenance.get("source_report_name") or ""))
            source_id = str(provenance.get("source_report_id") or "")
            if source_name and original_report_names({"source_report_name": source_name}) != [source_name]:
                raise ValueError(f"Invalid public source name: {payload_path}")
            if source_id and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", source_id):
                raise ValueError(f"Invalid public source ID: {payload_path}")
            source_fields = {key: value for key, value in
                             (("source_report_name", source_name), ("source_report_id", source_id)) if value}
            title = compact_space(str(raw_article.get("title") or ""))[:300]
            raw_content_value = raw_article.get("content")
            if raw_content_value is not None and not isinstance(raw_content_value, str):
                raise ValueError(f"Blog article {article_index} content must be text: {payload_path}")
            raw_content = str(raw_content_value or "")
            if len(raw_content) > BLOG_MAX_ARTICLE_HTML_CHARS:
                raise ValueError(f"Blog article {article_index} is too large: {payload_path}")
            if not title and not raw_content.strip():
                continue
            sanitized_content = sanitize_blog_html(raw_content)
            stored_content = sanitized_content or "<p>正文暂不可用。</p>"
            digest = compact_space(str(raw_article.get("digest") or ""))[:300]
            if not digest:
                digest = blog_html_text(stored_content)[:220]
            display_title = title or digest[:80] or "未命名文章"
            fingerprint = blog_article_fingerprint(display_title, stored_content)
            origin = {
                "source": source,
                "source_label": BLOG_SOURCE_LABELS[source],
                "date": date_value.isoformat(),
                "payload": relative_payload,
                "article_index": article_index,
            }
            existing = unique.get(fingerprint)
            if existing is not None:
                previous_last_date = str(existing.get("last_date") or existing.get("date") or "")
                origin_key = (source, date_value.isoformat(), relative_payload, article_index)
                known_origins = {
                    (row["source"], row["date"], row["payload"], row["article_index"])
                    for row in existing["origins"]
                }
                if origin_key not in known_origins:
                    existing["origins"].append(origin)
                    existing["last_date"] = max(existing["last_date"], date_value.isoformat())
                if date_value.isoformat() >= previous_last_date and stored_content:
                    existing["content"] = stored_content
                continue

            slug = blog_public_slug(date_value, fingerprint)
            unique[fingerprint] = {
                **source_fields,
                "fingerprint": fingerprint,
                "slug": slug,
                "legacy_slugs": [blog_legacy_slug(date_value, source, fingerprint)],
                "title": display_title,
                "author": compact_space(str(raw_article.get("author") or BLOG_PUBLIC_BRAND))[:100],
                "digest": digest,
                "content": stored_content,
                "date": date_value.isoformat(),
                "last_date": date_value.isoformat(),
                "source": source,
                "source_label": BLOG_SOURCE_LABELS[source],
                "source_order": BLOG_SOURCE_ORDER[source],
                "payload": relative_payload,
                "article_index": article_index,
                "origins": [origin],
            }

    rows = list(unique.values())
    rows.sort(key=lambda row: (row["source_order"], row["payload"], row["article_index"], row["title"]))
    rows.sort(key=lambda row: row["date"], reverse=True)
    return rows


def blog_source_label(source: str) -> str:
    return BLOG_SOURCE_LABELS.get(str(source or ""), "其他来源")


def normalize_blog_origins(origins: list[dict[str, Any]]) -> list[dict[str, str]]:
    unique: dict[tuple[str, str], dict[str, str]] = {}
    for origin in origins:
        if not isinstance(origin, dict):
            continue
        source = compact_space(str(origin.get("source") or ""))
        date_value = compact_space(str(origin.get("date") or ""))
        if not re.fullmatch(r"[a-z0-9_][a-z0-9_-]{0,80}", source):
            continue
        try:
            datetime.strptime(date_value, "%Y-%m-%d")
        except ValueError:
            continue
        unique[(source, date_value)] = {
            "source": source,
            "source_label": blog_source_label(source),
            "date": date_value,
        }
    return sorted(
        unique.values(),
        key=lambda row: (row["date"], BLOG_SOURCE_ORDER.get(row["source"], 999), row["source"]),
    )


def atomic_write_blog_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if path.exists():
        try:
            if path.read_text(encoding="utf-8") == serialized:
                return
        except (OSError, UnicodeDecodeError):
            pass
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass


def blog_archive_manifest(start_date: date) -> dict[str, Any]:
    return {
        "schema_version": BLOG_ARCHIVE_SCHEMA_VERSION,
        "start_date": start_date.isoformat(),
        "layout": "YYYYMMDD/<fingerprint>.json",
    }


def ensure_blog_archive_manifest(archive_root: Path, start_date: date) -> None:
    if archive_root.is_symlink() or (archive_root.exists() and not archive_root.is_dir()):
        raise ValueError(f"Blog archive root must be a regular directory: {archive_root}")
    manifest_path = archive_root / "manifest.json"
    expected = blog_archive_manifest(start_date)
    if not manifest_path.exists():
        existing_shards = list(archive_root.glob("*/*.json")) if archive_root.exists() else []
        if existing_shards:
            raise ValueError(f"Blog archive manifest is missing: {manifest_path}")
        atomic_write_blog_json(manifest_path, expected)
        return
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError(f"Blog archive manifest must be a regular file: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"Invalid Blog archive manifest: {manifest_path}") from error
    if manifest != expected:
        raise ValueError(
            f"Unsupported Blog archive manifest in {manifest_path}; "
            f"expected schema {BLOG_ARCHIVE_SCHEMA_VERSION} from {start_date.isoformat()}"
        )


def blog_archive_record(article: dict[str, Any]) -> dict[str, Any]:
    origins = normalize_blog_origins(list(article.get("origins") or []))
    return {
        "schema_version": BLOG_ARCHIVE_SCHEMA_VERSION,
        "fingerprint": str(article.get("fingerprint") or ""),
        "slug": str(article.get("slug") or ""),
        "legacy_slugs": sorted({
            str(value)
            for value in article.get("legacy_slugs", [])
            if re.fullmatch(r"[a-z0-9_-]{8,160}", str(value))
            and str(value) != str(article.get("slug") or "")
        }),
        **({"source_report_id": str(article["source_report_id"])} if article.get("source_report_id") else {}),
        **({"source_report_name": str(article["source_report_name"])} if article.get("source_report_name") else {}),
        **({"source_binding": ISSUE_BINDING} if article.get("source_binding") == ISSUE_BINDING else {}),
        "title": str(article.get("title") or ""),
        "author": str(article.get("author") or BLOG_PUBLIC_BRAND),
        "digest": str(article.get("digest") or ""),
        "content": str(article.get("content") or "<p>正文暂不可用。</p>"),
        "date": str(article.get("date") or ""),
        "last_date": str(article.get("last_date") or article.get("date") or ""),
        "source": str(article.get("source") or "legacy"),
        "origins": [
            {"source": origin["source"], "date": origin["date"]}
            for origin in origins
        ],
    }


def validate_blog_archive_record(data: Any, path: Path, start_date: date) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("schema_version") != BLOG_ARCHIVE_SCHEMA_VERSION:
        raise ValueError(f"Invalid Blog archive schema: {path}")
    fingerprint = str(data.get("fingerprint") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint) or path.stem != fingerprint:
        raise ValueError(f"Invalid Blog archive fingerprint: {path}")
    title = compact_space(str(data.get("title") or ""))[:300]
    slug = str(data.get("slug") or "")
    source = compact_space(str(data.get("source") or ""))
    date_value = str(data.get("date") or "")
    last_date = str(data.get("last_date") or date_value)
    if not title or not re.fullmatch(r"[a-z0-9_-]{8,160}", slug):
        raise ValueError(f"Invalid Blog archive title or slug: {path}")
    if not re.fullmatch(r"[a-z0-9_][a-z0-9_-]{0,80}", source):
        raise ValueError(f"Invalid Blog archive source: {path}")
    try:
        published = datetime.strptime(date_value, "%Y-%m-%d").date()
        modified = datetime.strptime(last_date, "%Y-%m-%d").date()
    except ValueError as error:
        raise ValueError(f"Invalid Blog archive date: {path}") from error
    if published < start_date or modified < published or path.parent.name != published.strftime("%Y%m%d"):
        raise ValueError(f"Blog archive path/date mismatch: {path}")
    expected_slug = blog_public_slug(published, fingerprint)
    legacy_slug = blog_legacy_slug(published, source, fingerprint)
    if slug not in {expected_slug, legacy_slug}:
        raise ValueError(f"Blog archive slug does not match its identity: {path}")
    legacy_slugs = {
        str(value)
        for value in data.get("legacy_slugs", [])
        if re.fullmatch(r"[a-z0-9_-]{8,160}", str(value))
    }
    if slug != expected_slug:
        legacy_slugs.add(slug)
    legacy_slugs.discard(expected_slug)
    content = str(data.get("content") or "")
    if not content or len(content) > BLOG_MAX_ARTICLE_HTML_CHARS or sanitize_blog_html(content) != content:
        raise ValueError(f"Blog archive contains unsanitized or invalid HTML: {path}")
    if blog_article_fingerprint(title, content) != fingerprint:
        raise ValueError(f"Blog archive fingerprint does not match title/content: {path}")
    if data.get("source_report_id") and not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", str(data["source_report_id"])):
        raise ValueError(f"Invalid Blog source report identifier: {path}")
    if data.get("source_report_name") and original_report_names({"source_report_name": data["source_report_name"]}) != [data["source_report_name"]]:
        raise ValueError(f"Invalid Blog source report name: {path}")
    raw_origins = data.get("origins")
    if not isinstance(raw_origins, list):
        raise ValueError(f"Blog archive origins must be a list: {path}")
    origins = normalize_blog_origins(raw_origins)
    if (
        not origins
        or len(origins) != len(raw_origins)
        or any(origin["date"] < date_value or origin["date"] > last_date for origin in origins)
        or max(origin["date"] for origin in origins) != last_date
        or not any(origin["source"] == source and origin["date"] == date_value for origin in origins)
    ):
        raise ValueError(f"Blog archive origins are incomplete: {path}")
    return {
        **({"source_report_id": str(data["source_report_id"])} if data.get("source_report_id") else {}),
        **({"source_report_name": str(data["source_report_name"])} if data.get("source_report_name") else {}),
        **({"source_binding": ISSUE_BINDING} if data.get("source_binding") == ISSUE_BINDING else {}),
        "fingerprint": fingerprint,
        "slug": expected_slug,
        "legacy_slugs": sorted(legacy_slugs),
        "title": title,
        "author": compact_space(str(data.get("author") or BLOG_PUBLIC_BRAND))[:100],
        "digest": compact_space(str(data.get("digest") or ""))[:300],
        "content": content,
        "date": date_value,
        "last_date": last_date,
        "source": source,
        "source_label": blog_source_label(source),
        "source_order": BLOG_SOURCE_ORDER.get(source, 999),
        "payload": "",
        "article_index": 0,
        "origins": origins,
    }


def load_blog_archive(archive_root: Path, start_date: date) -> list[dict[str, Any]]:
    ensure_blog_archive_manifest(archive_root, start_date)
    rows: list[dict[str, Any]] = []
    fingerprints: set[str] = set()
    shard_paths: list[Path] = []
    for entry in archive_root.iterdir():
        if entry.name == "manifest.json":
            continue
        if entry.is_symlink() or not entry.is_dir() or not re.fullmatch(r"\d{8}", entry.name):
            raise ValueError(f"Unexpected entry in Blog archive: {entry}")
        for path in entry.iterdir():
            if path.is_symlink() or not path.is_file() or path.suffix != ".json":
                raise ValueError(f"Unexpected Blog archive shard entry: {path}")
            shard_paths.append(path)
    for path in sorted(shard_paths):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Invalid Blog archive shard: {path}") from error
        row = validate_blog_archive_record(raw, path, start_date)
        if row["fingerprint"] in fingerprints:
            raise ValueError(f"Duplicate Blog archive fingerprint: {path}")
        fingerprints.add(row["fingerprint"])
        rows.append(row)
    return rows


def merge_blog_articles(
    archived_articles: list[dict[str, Any]],
    draft_articles: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged = {str(article.get("fingerprint") or ""): dict(article) for article in archived_articles}
    for draft in draft_articles:
        fingerprint = str(draft.get("fingerprint") or "")
        existing = merged.get(fingerprint)
        if existing is None:
            merged[fingerprint] = dict(draft)
            # Enroll a newly archived source once. Replaying a legacy article
            # with the same fingerprint must preserve its earlier contract.
            if draft.get("source_report_name"):
                merged[fingerprint]["source_binding"] = ISSUE_BINDING
            continue
        for field in ("source_report_name", "source_report_id"):
            incoming = draft.get(field)
            if incoming and not existing.get(field):
                existing[field] = incoming
        existing["legacy_slugs"] = sorted({
            *[str(value) for value in existing.get("legacy_slugs", []) if value],
            *[str(value) for value in draft.get("legacy_slugs", []) if value],
        })
        origins = normalize_blog_origins(list(existing.get("origins") or []) + list(draft.get("origins") or []))
        existing["origins"] = origins
        existing["last_date"] = max(
            str(existing.get("last_date") or existing.get("date") or ""),
            str(draft.get("last_date") or draft.get("date") or ""),
        )
        if draft.get("content"):
            existing["content"] = draft["content"]
        if not existing.get("digest") and draft.get("digest"):
            existing["digest"] = draft["digest"]
        if not existing.get("author") and draft.get("author"):
            existing["author"] = draft["author"]
    rows = [article for fingerprint, article in merged.items() if fingerprint]
    rows.sort(key=lambda row: (row.get("source_order", 999), row.get("payload", ""), row.get("article_index", 0), row.get("title", "")))
    rows.sort(key=lambda row: str(row.get("date") or ""), reverse=True)
    return rows


def persist_blog_archive(archive_root: Path, articles: list[dict[str, Any]], start_date: date) -> None:
    ensure_blog_archive_manifest(archive_root, start_date)
    for article in articles:
        record = blog_archive_record(article)
        date_folder = str(record["date"]).replace("-", "")
        path = archive_root / date_folder / f'{record["fingerprint"]}.json'
        atomic_write_blog_json(path, record)


def blog_source_badges(article: dict[str, Any]) -> str:
    seen: set[str] = set()
    badges: list[str] = []
    origins = sorted(
        article.get("origins", []),
        key=lambda row: (row.get("date", ""), BLOG_SOURCE_ORDER.get(str(row.get("source") or ""), 999)),
    )
    for origin in origins:
        source = str(origin.get("source") or "")
        label = blog_public_text(str(origin.get("source_label") or BLOG_SOURCE_LABELS.get(source) or "其他来源"))
        if not source or label in seen:
            continue
        seen.add(label)
        # `source` is an internal ingestion key (for example xhs_notes).  The
        # public Blog should only expose the editorial label, including in
        # hover text and accessibility output.
        badges.append(f'<span class="blog-source-badge">{html_escape(label)}</span>')
    return "".join(badges)


def blog_origin_details(article: dict[str, Any]) -> str:
    rows: list[str] = []
    origins = sorted(
        article.get("origins", []),
        key=lambda row: (row.get("date", ""), BLOG_SOURCE_ORDER.get(str(row.get("source") or ""), 999)),
    )
    seen: set[tuple[str, str]] = set()
    for origin in origins:
        source = str(origin.get("source") or "")
        date_value = str(origin.get("date") or "")
        key = (source, date_value)
        if key in seen:
            continue
        seen.add(key)
        label = blog_public_text(str(origin.get("source_label") or BLOG_SOURCE_LABELS.get(source) or "其他来源"))
        rows.append(f"{html_escape(date_value)} · {html_escape(label)}")
    return "；".join(rows)


def blog_csp_meta() -> str:
    return (
        '<meta http-equiv="Content-Security-Policy" '
        'content="default-src &#39;none&#39;; style-src &#39;self&#39; &#39;unsafe-inline&#39;; '
        'script-src &#39;self&#39;; connect-src &#39;self&#39;; '
        'img-src &#39;self&#39; https: data:; font-src &#39;self&#39; data:; base-uri &#39;none&#39;; '
        'form-action &#39;none&#39;; frame-ancestors &#39;none&#39;">'
    )


def bbg_timestamp(seconds: Any) -> str:
    total = max(0, int(float(seconds)))
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def load_bbg_show_articles(archive_root: Path) -> list[dict[str, Any]]:
    """Render published bilingual clip scripts without rewriting either language."""
    if not archive_root.exists():
        return []
    articles = []
    seen = set()
    for path in sorted(archive_root.glob("*.json")):
        row = json.loads(path.read_text(encoding="utf-8"))
        slug = str(row.get("slug", ""))
        if row.get("schema_version") != 1 or not re.fullmatch(r"bbg-\d{8}-[a-f0-9]{16}", slug):
            raise ValueError(f"Invalid BBG Show archive schema: {path.name}")
        if slug in seen:
            raise ValueError("Duplicate BBG Show article slug")
        seen.add(slug)
        date_value = str(row.get("date", ""))
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_value):
            raise ValueError("Invalid BBG Show publication date")
        date.fromisoformat(date_value)
        article_id = str(row.get("id", ""))
        if (not re.fullmatch(r"[a-f0-9]{64}", article_id)
                or slug != f"bbg-{date_value.replace('-', '')}-{article_id[:16]}"):
            raise ValueError("BBG Show slug does not match its identity and publication date")
        clip_start, clip_end = row.get("start"), row.get("end")
        def valid_time(value: Any) -> bool:
            return (not isinstance(value, bool) and isinstance(value, (int, float))
                    and math.isfinite(value) and 0 <= value <= 7 * 24 * 60 * 60)
        if not valid_time(clip_start) or not valid_time(clip_end) or clip_end <= clip_start:
            raise ValueError("Invalid BBG Show clip timestamps")
        segments = row.get("segments")
        if not isinstance(segments, list) or not segments:
            raise ValueError("BBG Show script must contain bilingual segments")
        pairs = []
        previous_start = clip_start - 0.1
        for index, segment in enumerate(segments, 1):
            if not isinstance(segment, dict) or not all(isinstance(segment.get(lang), str) and segment[lang].strip() for lang in ("zh", "en")):
                raise ValueError("BBG Show segment is missing a language")
            segment_start, segment_end = segment.get("start"), segment.get("end")
            if (not valid_time(segment_start) or not valid_time(segment_end)
                    or segment_end <= segment_start or segment_start < previous_start
                    or segment_start < clip_start - 0.1 or segment_end > clip_end + 0.1):
                raise ValueError("Invalid BBG Show segment timestamps")
            previous_start = segment_start
            start = bbg_timestamp(segment["start"])
            end = bbg_timestamp(segment["end"])
            pairs.append(
                f'<section class="bbg-pair" id="segment-{index}">'
                f'<p class="bbg-time">{start} – {end}</p>'
                f'<div class="bbg-pair-text"><p class="bbg-zh" lang="zh-Hans"><span class="bbg-language">中文</span>{html_escape(segment["zh"])}</p>'
                f'<p class="bbg-en" lang="en"><span class="bbg-language">ENGLISH</span>{html_escape(segment["en"])}</p></div></section>'
            )
        title = str(row.get("title") or "BBG Show 双语片段")
        speaker = str(row.get("speaker") or "节目访谈")
        source_url = sanitize_blog_url(str(row.get("source_url") or ""))
        parsed_source = urlsplit(source_url)
        source_host = parsed_source.hostname or ""
        allowed_hosts = ("bloomberg.com", "youtube.com", "youtu.be", "ark-invest.com", "arkinvest.com")
        if (parsed_source.scheme != "https" or parsed_source.username or parsed_source.password
                or parsed_source.port not in (None, 443)
                or not any(source_host == host or source_host.endswith("." + host) for host in allowed_hosts)):
            raise ValueError("BBG Show script requires a public source link")
        source_link = f'<a href="{html_escape(source_url, quote=True)}" target="_blank" rel="noopener noreferrer">查看节目来源 ↗</a>'
        content = (
            '<p class="bbg-intro">以下为已发布视频片段的中英对照脚本，保留逐段字幕与节目时间，便于阅读和回看。</p>'
            f'<div class="bbg-script-meta"><span>讲述人：{html_escape(speaker)}</span><span>{len(segments)} 组对照</span>{source_link}</div>'
            '<div class="bbg-transcript">' + "".join(pairs) + '</div>'
            '<p class="bbg-transcript-note">本页为视频片段的字幕整理，非整期节目全文。转写与翻译可能存在误差，请结合节目原声核对。</p>'
        )
        articles.append({
            "slug": slug, "date": date_value, "last_date": date_value,
            "title": title, "digest": segments[0]["zh"][:200], "author": "BBG Show",
            "content": content, "bbg_script": True,
            "origins": [{"source": "bbg-show", "source_label": "BBG Show 中英对照", "date": date_value}],
        })
    return sorted(articles, key=lambda row: (row["date"], row["slug"]), reverse=True)


def render_bbg_show_module(articles: list[dict[str, Any]]) -> str:
    cards = []
    for article in articles[:4]:
        cards.append(
            '<article class="blog-card bbg-preview-card">'
            f'<p class="blog-card-meta"><time datetime="{article["date"]}">{article["date"]}</time><span>中英对照</span></p>'
            f'<h3><a href="{article["slug"]}.html">{html_escape(article["title"])}</a></h3>'
            f'<p>{html_escape(article["digest"])}</p>'
            f'<a class="blog-read-more" href="{article["slug"]}.html">阅读双语脚本 →</a></article>'
        )
    content = '<div class="blog-card-grid">' + "".join(cards) + '</div>' if cards else '<p>双语脚本整理后将展示在这里。</p>'
    return (
        '<section class="bbg-blog-module" id="blogBbgShow" aria-labelledby="bbgShowTitle">'
        '<div class="bbg-module-heading"><div><p class="blog-kicker">BBG SHOW · BILINGUAL SCRIPTS</p>'
        '<h2 id="bbgShowTitle">BBG Show 中英对照</h2><p>从节目片段到可阅读的双语脚本，逐段对照、保留时间与来源。</p></div>'
        f'<a class="blog-read-more" href="bbg-show.html">查看全部 {len(articles)} 篇 →</a></div>{content}</section>'
    )


def render_blog_index(
    articles: list[dict[str, Any]],
    base_url: str,
    start_date: date,
    page_number: int = 1,
    page_size: int = BLOG_INDEX_PAGE_SIZE,
    bbg_articles: list[dict[str, Any]] | None = None,
    collection: str = "blog",
) -> str:
    total_pages = page_count(len(articles), page_size)
    page_number = max(1, min(page_number, total_pages))
    start = (page_number - 1) * page_size
    page_articles = articles[start:start + page_size]
    bbg_collection = collection == "bbg-show"
    collection_path = ("blog/bbg-show.html" if page_number == 1 else f"blog/bbg-show-{page_number}.html") if bbg_collection else collection_page_path("blog", page_number)
    canonical = url_join(base_url, collection_path)
    page_suffix = "" if page_number == 1 else f" · 第 {page_number} 页"
    collection_name = "BBG Show 中英对照" if bbg_collection else f"{BLOG_PUBLIC_BRAND} Blog"
    collection_description = (
        "BBG Show 已发布视频片段的中英双语脚本，逐段对照，保留节目时间与来源。"
        if bbg_collection else f"{BLOG_PUBLIC_BRAND}每日 Market Views PDF、研究文章与 BBG Show 双语脚本；按日期阅读研究观点与来源。"
    )
    page_title = f"{collection_name}{page_suffix} | {'双语节目脚本' if bbg_collection else '每日研报与研究文章'}"
    grouped: dict[str, list[dict[str, Any]]] = {}
    for article in page_articles:
        grouped.setdefault(str(article.get("date") or ""), []).append(article)
    sections: list[str] = []
    for date_value, date_articles in grouped.items():
        cards = []
        for article in date_articles:
            public_title = blog_public_title(str(article.get("title") or ""))
            cards.append(
                '<article class="blog-card">'
                '<div class="blog-card-meta">'
                f'<time datetime="{html_escape(date_value, quote=True)}">{html_escape(date_value)}</time>'
                f'{blog_source_badges(article)}'
                '</div>'
                f'<h2><a href="{html_escape(article["slug"], quote=True)}.html">{html_escape(public_title)}</a></h2>'
                f'<p>{html_escape(blog_public_digest(str(article.get("digest") or "")))}</p>'
                f'<a class="blog-read-more" href="{html_escape(article["slug"], quote=True)}.html">阅读全文</a>'
                '</article>'
            )
        sections.append(
            '<section class="blog-day">'
            f'<h2 class="blog-day-title"><time datetime="{html_escape(date_value, quote=True)}">{html_escape(date_value)}</time></h2>'
            f'<div class="blog-card-grid">{"".join(cards)}</div>'
            '</section>'
        )
    if not sections:
        sections.append(
            '<section class="blog-empty">'
            f'<h2>内容将从 {html_escape(start_date.isoformat())} 起发布</h2>'
            '<p>公众号正文进入每日草稿后，会在这里自动生成可长期访问的静态文章。</p>'
            '</section>'
        )
    json_ld = {
        "@context": "https://schema.org",
        "@type": "Blog",
        "name": f"{collection_name}{page_suffix}",
        "description": collection_description,
        "url": canonical,
        "inLanguage": ["zh-Hans", "en"] if bbg_collection else "zh-Hans",
        "publisher": {
            "@type": "Organization",
            "@id": f"{url_join(base_url, '/')}#organization",
            "name": BLOG_PUBLIC_BRAND,
            "url": url_join(base_url, "/"),
        },
        "blogPost": [
            {
                "@type": "BlogPosting",
                "headline": blog_public_title(str(article.get("title") or "")),
                "datePublished": article["date"],
                "url": url_join(base_url, f'blog/{article["slug"]}.html'),
            }
            for article in page_articles
        ],
    }
    pagination = render_collection_pagination(page_number, total_pages, "Blog 文章分页")
    if bbg_collection:
        pagination = re.sub(r'href="page-(\d+)\.html"', r'href="bbg-show-\1.html"', pagination)
        pagination = pagination.replace('href="index.html"', 'href="bbg-show.html"').replace('href="./"', 'href="bbg-show.html"')
    market_views_block = ""
    if page_number == 1 and not bbg_collection:
        market_views_block = f"""
      <section class="blog-market-views" id="blogMarketViews" aria-labelledby="blogMarketViewsTitle">
        <div class="blog-market-views-heading">
          <div>
            <p class="blog-kicker">DAILY MARKET VIEWS</p>
            <h2 id="blogMarketViewsTitle">每日 Market Views</h2>
            <p class="blog-market-description">先读最新日报，快速浏览研究观点与配套图表。</p>
          </div>
          <p>开通时长至少 1 个月的会员可下载 PDF。</p>
        </div>
        <div id="blogMarketViewsAccess" class="status-line" aria-live="polite"></div>
        <div id="blogMarketViewsList" class="blog-market-views-list">
          <div class="loading-state"><span class="loading-spinner" aria-hidden="true"></span><span>正在读取每日 PDF…</span></div>
        </div>
        <noscript><p>PDF 下载需要启用 JavaScript 并登录。下方研究文章可直接阅读。</p></noscript>
      </section>"""
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>{html_escape(page_title)}</title>
    <meta name="description" content="{html_escape(collection_description, quote=True)}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical, quote=True)}">
    <meta property="og:type" content="website">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="{html_escape(page_title, quote=True)}">
    <meta property="og:description" content="{html_escape(collection_description, quote=True)}">
    <meta property="og:url" content="{html_escape(canonical, quote=True)}">
    <meta property="og:image" content="{html_escape(url_join(base_url, 'assets/social-card.jpg'), quote=True)}">
    <meta property="og:image:width" content="1200">
    <meta property="og:image:height" content="630">
    <meta property="og:image:alt" content="{BLOG_PUBLIC_BRAND}">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:image" content="{html_escape(url_join(base_url, 'assets/social-card.jpg'), quote=True)}">
    <meta name="twitter:title" content="{html_escape(page_title, quote=True)}">
    <meta name="twitter:description" content="{html_escape(collection_description, quote=True)}">
    {blog_csp_meta()}
    <link rel="stylesheet" href="../assets/styles.css">
    <link rel="stylesheet" href="../assets/blog.css">
    <script defer src="../assets/site-runtime.js"></script>
    <script defer src="../assets/contact.js"></script>
    <script defer src="../assets/analytics.js"></script>
    <script defer src="../assets/app.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body class="blog-page" data-page="blog">
    <header class="topbar blog-topbar">
      <a class="brand compact" href="../" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="../assets/app-mark.svg" alt="" width="30" height="30">
        <span>{BLOG_PUBLIC_BRAND}</span>
      </a>
      <nav class="topbar-actions" aria-label="站点导航">
        <a class="topbar-link" href="../">首页</a>
        <a class="topbar-link is-active" href="./" aria-current="page">Blog</a>
        <a class="topbar-link" href="../newsfeed.html">Newsfeed</a>
        <a class="topbar-link" href="../reports/">报告索引</a>
        <button id="accountGate" class="account-button" type="button">登录</button>
      </nav>
    </header>
    <main class="blog-shell">
      <header class="blog-hero">
        <p class="blog-kicker">{BLOG_PUBLIC_BRAND} · DAILY RESEARCH</p>
        <h1>{'BBG Show 中英对照' if bbg_collection else '每日研究，集中阅读'}{page_suffix}</h1>
        <p><a href="/cn/">对照阅读投行研报和中文解读</a></p>
        <p>{'按节目与片段整理已发布的双语脚本，中文和英文逐段对应，可回到节目来源核对。' if bbg_collection else '下载每日 Market Views，阅读专题研究，或逐段查看财经节目中英脚本。'}</p>
        <nav class="blog-module-nav" aria-label="Blog 内容模块"><a href="{'./#blogMarketViews' if page_number != 1 or bbg_collection else '#blogMarketViews'}">最新日报</a><a href="{'./#blogResearch' if bbg_collection else '#blogResearch'}">研究文章</a><a href="{'bbg-show.html' if bbg_collection else './#blogBbgShow'}"{' aria-current="page"' if bbg_collection else ''}>BBG Show 中英对照</a><a href="../research.html">AI 研究</a></nav>
      </header>
      {market_views_block}
      <section class="blog-research" id="blogResearch" aria-labelledby="blogResearchTitle">
      <div class="blog-section-heading"><div><p class="blog-kicker">{'BILINGUAL SCRIPTS' if bbg_collection else 'RESEARCH ARTICLES'}</p><h2 id="blogResearchTitle">{'节目脚本' if bbg_collection else '研究文章'}</h2></div><p>{len(articles)} 篇 · 第 {page_number}/{total_pages} 页</p></div>
      {pagination}
      {"".join(sections)}
      {pagination}
      </section>
      {render_bbg_show_module(bbg_articles or []) if page_number == 1 and not bbg_collection else ''}
    </main>
    <footer class="legal-footer blog-footer">
      <a href="../">首页检索</a>
      <a href="../reports/">报告索引</a>
      <a href="../about.html">关于{BLOG_PUBLIC_BRAND}</a>
      <a href="../terms.html">Terms of Service</a>
      <a href="../?request=membership">申请加入会员</a>
    </footer>
  </body>
</html>
"""


def source_first_reading(article: dict[str, Any]) -> bool:
    """Restrict this layout to new, uniquely matched readings. Reprints retain their first date."""
    report = article.get("_source_report")
    return bool(
        not article.get("bbg_script") and article.get("source_binding") == ISSUE_BINDING
        and article.get("_source_status") == "matched" and isinstance(report, dict)
        and valid_page_date(str(article.get("date") or "")) >= "2027-01-01"
        and re.fullmatch(r"[a-f0-9]{24}", str(report.get("id") or ""))
        and article.get("source_report_id") == report["id"]
    )


def reading_excerpt(article: dict[str, Any]) -> str:
    digest = blog_public_digest(str(article.get("digest") or ""))
    if not source_first_reading(article) or article["date"] < SOURCE_DETAILS_FROM:
        return digest
    lead = dated_reading_sentence(str(article.get("content") or ""), str(article.get("title") or ""), digest)
    return blog_public_digest(lead) if lead else digest


def render_blog_article(article: dict[str, Any], base_url: str) -> str:
    canonical = url_join(base_url, f'blog/{article["slug"]}.html')
    lastmod = blog_page_lastmod(article)
    title = blog_public_title(str(article.get("title") or ""))
    browser_title = reading_browser_title(article)
    digest = reading_excerpt(article)
    seo_description = blog_seo_description(digest)
    author = blog_public_author(str(article.get("author") or ""))
    collection_name = "BBG Show 中英对照" if article.get("bbg_script") else "Blog"
    collection_href = "bbg-show.html" if article.get("bbg_script") else "./"
    collection_url = url_join(base_url, "blog/bbg-show.html" if article.get("bbg_script") else "blog/")
    parsed_base = urlsplit(str(base_url or "").strip())
    if parsed_base.scheme != "https" or not parsed_base.hostname:
        raise ValueError("Blog base URL must be an HTTPS origin")
    article_content = re.sub(
        r"portal\.example\.(?:invalid|com)",
        parsed_base.hostname,
        str(article.get("content") or ""),
        flags=re.I,
    )
    if not article.get("bbg_script"):
        article_content = blog_public_text(article_content)
        # Keep legacy editorial formatting out of verbatim bilingual scripts.
        article_content = article_content.replace("编辑评论", "KC评论")
        article_content = re.sub(r"。\s*[，,]", "。", article_content)
        article_content = re.sub(r"[，,；;：:]\s*。", "。", article_content)
    # A more precise preview must not reorder the original topic and issuer links.
    discovery_fields = (blog_title_core(title), blog_public_digest(str(article.get("digest") or "")),
                        blog_html_text(article_content))
    related_institutions = blog_related_institution_hubs(*discovery_fields)
    related_topics = blog_related_topic_hubs(*discovery_fields)
    discovery_sections: list[str] = []
    if related_institutions:
        institution_links = []
        for definition in related_institutions:
            label = (
                "伯恩斯坦研报（Bernstein Research）"
                if definition["slug"] == "bernstein"
                else f"{definition['name_zh']}研报（{definition['name']}）"
            )
            institution_links.append(
                f'<a href="../{html_escape(institution_hub_path(definition), quote=True)}">'
                f"{html_escape(label)}</a>"
            )
        discovery_sections.append(
            "<div><strong>相关机构索引：</strong>" + " · ".join(institution_links) + "</div>"
        )
    if related_topics:
        topic_links = [
            f'<a href="../{html_escape(topic_hub_path(definition), quote=True)}">'
            f"{html_escape(definition['name_zh'])}研报（{html_escape(definition['label'])}）</a>"
            for definition in related_topics
        ]
        discovery_sections.append(
            "<div><strong>相关主题索引：</strong>" + " · ".join(topic_links) + "</div>"
        )
    related_discovery = (
        '<aside class="blog-related-discovery">' + "".join(discovery_sections) + "</aside>"
        if discovery_sections else ""
    )
    image_match = re.search(r'<img\b[^>]*\bsrc="([^"]+)"', article_content, re.IGNORECASE)
    image_url = html_unescape(image_match.group(1)) if image_match else url_join(base_url, "assets/social-card.jpg")
    author_schema: dict[str, Any] = {"@type": "Organization", "name": author}
    if author == BLOG_PUBLIC_BRAND:
        author_schema["url"] = url_join(base_url, "about.html")
    article_schema: dict[str, Any] = {
        "@type": "BlogPosting",
        "@id": f"{canonical}#article",
        "headline": title,
        "description": seo_description,
        "datePublished": article["date"],
        "dateModified": lastmod,
        "url": canonical,
        "mainEntityOfPage": {"@id": f"{canonical}#webpage"},
        "inLanguage": ["zh-Hans", "en"] if article.get("bbg_script") else "zh-Hans",
        "author": author_schema,
        "publisher": {
            "@type": "Organization",
            "@id": f"{url_join(base_url, '/')}#organization",
            "name": BLOG_PUBLIC_BRAND,
            "url": url_join(base_url, "/"),
        },
        "isPartOf": {"@type": "Blog", "name": collection_name if article.get("bbg_script") else f"{BLOG_PUBLIC_BRAND} Blog", "url": collection_url},
        "keywords": blog_public_keywords(article),
    }
    source_card, source_schema = render_blog_source_card(article, base_url)
    byline = f"作者：{html_escape(author)} · 来源：{blog_origin_details(article)}"
    actions = """<a class="btn" href="../research.html">开始 AI 研究</a>
          <button type="button" class="account-button" data-auth-open="register" data-auth-placement="blog_article" data-guest-only>免费注册</button>"""
    if source_first_reading(article):
        # Keep the provenance card's one-to-one link separate from the account actions.
        byline = f"中文解读 · {html_escape(author)}"
        if len(article.get("origins") or []) > 1:
            byline += " · " + blog_origin_details(article)
        lead = f"""<div class="blog-reading-links">
          {source_card}
          <aside class="blog-next-step" aria-label="继续研究">{actions}</aside>
        </div>"""
    else:
        lead = f"""<aside class="blog-next-step" aria-label="继续研究">
          <div><strong>把阅读变成自己的研究</strong><p>用自然语言比较多份研报，查看可核对的文字与图表来源。</p></div>
          {actions}
        </aside>
        {source_card}"""
    if source_schema:
        article_schema["citation"] = source_schema
        article_schema["isBasedOn"] = {"@id": source_schema["@id"]}
    about_entities: list[dict[str, Any]] = []
    for definition in related_institutions:
        if definition["slug"] == "bernstein":
            # Retain the previously published Bernstein entity shape so
            # existing structured-data consumers see a compatible object.
            about_entities.append({
                "@type": "Organization",
                "@id": f"{url_join(base_url, BERNSTEIN_PAGE_PATH)}#organization",
                "name": "Bernstein Research",
                "alternateName": ["伯恩斯坦", "Sanford C. Bernstein"],
            })
            continue
        alternate_names = list(dict.fromkeys((definition["name_zh"], *definition["aliases"])))
        about_entities.append({
            "@type": "Organization",
            "@id": f"{url_join(base_url, institution_hub_path(definition))}#organization",
            "name": definition["name"],
            "alternateName": alternate_names,
        })
    for definition in related_topics:
        topic_url = url_join(base_url, topic_hub_path(definition))
        about_entities.append({
            "@type": "Thing",
            "@id": f"{topic_url}#topic",
            "name": definition["label"],
            "alternateName": definition["name_zh"],
            "url": topic_url,
        })
    if about_entities:
        article_schema["about"] = about_entities[0] if len(about_entities) == 1 else about_entities
    if image_url:
        article_schema["image"] = [image_url]
    json_ld = {
        "@context": "https://schema.org",
        "@graph": [
            article_schema,
            {
                "@type": "WebPage",
                "@id": f"{canonical}#webpage",
                "name": browser_title,
                "description": seo_description,
                "url": canonical,
                "dateModified": lastmod,
                "inLanguage": "zh-Hans",
                "mainEntity": {"@id": f"{canonical}#article"},
                "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
            },
            {
                "@type": "BreadcrumbList",
                "itemListElement": [
                    {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                    {"@type": "ListItem", "position": 2, "name": collection_name, "item": collection_url},
                    {"@type": "ListItem", "position": 3, "name": title, "item": canonical},
                ],
            },
        ],
    }
    og_image = f'<meta property="og:image" content="{html_escape(image_url, quote=True)}">' if image_url else ""
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <link rel="icon" href="/favicon.svg" type="image/svg+xml">
    <title>{html_escape(browser_title)}</title>
    <meta name="description" content="{html_escape(seo_description, quote=True)}">
    <meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
    <link rel="canonical" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="zh-Hans" href="{html_escape(canonical, quote=True)}">
    <link rel="alternate" hreflang="x-default" href="{html_escape(canonical, quote=True)}">
    <meta property="og:type" content="article">
    <meta property="og:locale" content="zh_CN">
    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">
    <meta property="og:title" content="{html_escape(browser_title, quote=True)}">
    <meta property="og:description" content="{html_escape(seo_description, quote=True)}">
    <meta property="og:url" content="{html_escape(canonical, quote=True)}">
    {og_image}
    <meta property="og:image:alt" content="{html_escape(title, quote=True)}">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:title" content="{html_escape(browser_title, quote=True)}">
    <meta name="twitter:description" content="{html_escape(seo_description, quote=True)}">
    <meta name="twitter:image" content="{html_escape(image_url, quote=True)}">
    {blog_csp_meta()}
    <link rel="stylesheet" href="../assets/styles.css">
    <link rel="stylesheet" href="../assets/blog.css">
    <script defer src="../assets/site-runtime.js"></script>
    <script defer src="../assets/contact.js"></script>
    <script defer src="../assets/analytics.js"></script>
    <script defer src="../assets/app.js"></script>
    <script type="application/ld+json">{render_json_ld(json_ld)}</script>
  </head>
  <body class="blog-page blog-article-page" data-page="blog-article" data-report-title="{html_escape(title, quote=True)}" data-source="blog">
    <header class="topbar blog-topbar">
      <a class="brand compact" href="../" aria-label="{BLOG_PUBLIC_BRAND} home">
        <img src="../assets/app-mark.svg" alt="" width="30" height="30">
        <span>{BLOG_PUBLIC_BRAND}</span>
      </a>
      <nav class="topbar-actions" aria-label="站点导航">
        <a class="topbar-link" href="../">首页</a>
        <a class="topbar-link is-active" href="./">Blog</a>
        <a class="topbar-link" href="../reports/">报告索引</a>
        <button id="accountGate" class="account-button" type="button">登录 / 注册</button>
      </nav>
    </header>
    <main class="blog-article-shell">
      <a class="blog-back" href="{collection_href}">← 返回 {collection_name}</a>
      <article class="blog-article">
        <header class="blog-article-header">
          <nav aria-label="面包屑"><a href="../">首页</a> › <a href="{collection_href}">{collection_name}</a> › <span aria-current="page">正文</span></nav>
          <div class="blog-card-meta">
            <time datetime="{html_escape(article["date"], quote=True)}">{html_escape(article["date"])}</time>
            {blog_source_badges(article)}
          </div>
          <h1>{html_escape(title)}</h1>
          {f'<p class="blog-digest">{html_escape(digest)}</p>' if digest else ''}
          <p class="blog-byline">{byline}</p>
        </header>
        {lead}
        {related_discovery}
        <div class="blog-article-content">
          {article_content}
        </div>
      </article>
    </main>
    <footer class="legal-footer blog-footer">
      <a href="./">Blog</a>
      <a href="../">首页检索</a>
      <a href="../reports/">报告索引</a>
      <a href="../about.html">关于{BLOG_PUBLIC_BRAND}</a>
      <a href="../?request=support">联系KC桌面</a>
    </footer>
  </body>
</html>
"""


def render_blog_legacy_redirect(article: dict[str, Any], base_url: str) -> str:
    target = f'{article["slug"]}.html'
    canonical = url_join(base_url, f"blog/{target}")
    return f"""<!doctype html>
<html lang="zh-Hans">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta name="robots" content="noindex,follow">
    <meta http-equiv="refresh" content="0; url={html_escape(target, quote=True)}">
    <link rel="canonical" href="{html_escape(canonical, quote=True)}">
    <title>文章地址已更新 | {BLOG_PUBLIC_BRAND} Blog</title>
  </head>
  <body>
    <p>文章地址已更新，<a href="{html_escape(target, quote=True)}">点击继续阅读</a>。</p>
  </body>
</html>
"""


@lru_cache(maxsize=1)
def discovery_editorial_overrides() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "portal_suite" / "discovery_editorial.json"
    if not path.is_file():
        return {}
    data = load_json(path)
    if data.get("schema_version") != 1 or not isinstance(data.get("articles"), dict):
        raise ValueError("Invalid discovery editorial overrides")
    return data["articles"]


def prepare_blog_discovery(articles: list[dict[str, Any]], report_items: list[dict[str, Any]], withheld_slugs: set[str] | None = None,
                           retired_ids: set[str] | None = None) -> list[dict[str, Any]]:
    source_index = ReportSourceIndex(report_items, INSTITUTION_HUBS)
    overrides = discovery_editorial_overrides()
    def permitted_copy(row):
        return row["id"] not in (retired_ids or set()) and not member_only_report(row)

    result = []
    for raw in articles:
        article = dict(raw)
        article.pop("_source_report", None)
        status, report = source_index.resolve(article, permitted=permitted_copy)
        article["_source_status"] = status
        if report is not None:
            article["_source_report"] = report
            article["source_report_id"] = str(report["id"])
        names = original_report_names(article)
        # Keep independent reporting that mentions a bank. Withhold translations
        # and commentary reproducing its reports, including archive-only names.
        slugs = {str(value) for value in [article.get("slug"), *(article.get("legacy_slugs") or [])] if value}
        linked_ids = {str(raw.get("source_report_id") or ""), str((report or {}).get("id") or "")}
        retired_source = (bool(linked_ids & (retired_ids or set())) or member_only_report(report)
                          or member_only_report(article)
                          or member_only_report(source_index.by_id.get(str(raw.get("source_report_id") or "")))
                          or any(member_only_report({"filename": name}) for name in names))
        if slugs & (withheld_slugs or set()) or (not article.get("bbg_script") and retired_source):
            if withheld_slugs is not None:
                withheld_slugs.update(slugs)
            continue
        if len(names) == 1 and article.get("source_binding") != ISSUE_BINDING:
            article["source_report_name"] = public_source_text(names[0])
        override = overrides.get(str(article.get("slug") or ""), {})
        body = blog_html_text(str(article.get("content") or ""))
        previous_title = str(article.get("title") or "")
        if (override.get("title") and override.get("expected_title") == previous_title
                and override.get("required_terms")
                and all(term.casefold() in body.casefold() for term in override["required_terms"])):
            article["title"] = public_brand_text(override["title"])
        elif not article.get("bbg_script") and set(title_quality_flags(str(article.get("title") or ""))) & {"unfinished_title", "editorial_fragment"} and len(names) == 1:
            # A recognizable full original title is safer than an invented repair.
            article["title"] = public_source_text(strip_extension(names[0]))
        source_title = str((report or {}).get("title") or (names[0] if len(names) == 1 else ""))
        article["title"] = repair_institution_prefix(source_title, str(article.get("title") or ""), INSTITUTION_HUBS)
        if not article.get("bbg_script"):
            # Presentation-only cleanup. The persisted source title/content and
            # fingerprint remain untouched, including the old inline heading.
            if article["title"] != previous_title:
                escaped_old = re.escape(html_escape(previous_title))
                content = str(article.get("content") or "")
                leading, rest = content[:1800], content[1800:]
                leading = re.sub(r"(<(?:p|h[1-6])\b[^>]*>)\s*" + escaped_old + r"\s*(</(?:p|h[1-6])>)",
                                 lambda match: match[1] + html_escape(article["title"]) + match[2], leading, count=1)
                article["content"] = leading + rest
            digest = compact_space(str(article.get("digest") or ""))
            digest = re.sub(r"^(?:外资精译|研报精译|每日研报)\s+", "", digest)
            if previous_title and digest.startswith(previous_title):
                digest = digest[len(previous_title):].strip()
            # Historic payload digests were clipped before reaching the builder.
            # Preserve short phrases; longer prose must end at a real sentence.
            if len(digest) > 120 and not re.search(r"[。！？.!?][\"'”’）)]*$", digest):
                digest = sentence_excerpt(digest, min(300, len(digest) - 1))
            article["digest"] = sentence_excerpt(digest, 300) or f"阅读《{article['title']}》的中文解读及来源信息。"
        article["_discovery_topics"] = editorial_topic_labels(str(article.get("title") or ""),
                                                           str(article.get("digest") or ""), SEO_INDUSTRY_RULES)
        article["_discovery_institutions"] = [row["slug"] for row in blog_related_institution_hubs(
            str(article.get("title") or ""), str(article.get("digest") or ""), "")]
        result.append(article)
    return result


def render_blog_source_card(article: dict[str, Any], base_url: str) -> tuple[str, dict[str, Any] | None]:
    report = article.get("_source_report")
    binding = ' data-issue-binding="1"' if article.get("source_binding") == ISSUE_BINDING else ""
    if not isinstance(report, dict) or article.get("_source_status") != "matched":
        if article.get("_source_status") in {"ambiguous", "conflict", "unmatched"}:
            return (f'<aside class="blog-source-card"{binding}><h2>来源核对</h2><p>正文保留原始报告名称；尚未与目录中的唯一报告建立关联，请按原始标题核对。</p></aside>', None)
        return "", None
    canonical = url_join(base_url, report_seo_path(str(report["id"])))
    original = item_source_title(report) or item_display_title(report)
    if source_first_reading(article) and str(article.get("date") or "") >= SOURCE_DETAILS_FROM:
        original = public_cover_title(report) or original
    published = item_published_date(report)
    date_label = "原报告发布日期" if published else "目录收录日期"
    date_value = published or item_listing_date(report) or "待核验"
    schema = {"@type": "Report", "@id": canonical + "#report", "name": original, "url": canonical}
    publisher = item_institution_schema(report, base_url)
    if publisher:
        schema["publisher"] = publisher
    if published:
        schema["datePublished"] = published
    if source_first_reading(article):
        details = [item_institution(report)]
        pages = report.get("page_count")
        if type(pages) is int and pages > 0:
            details.append(f"{pages} 页")
        if published:
            details.append(f"{published} 发布")
        elif valid_page_date(date_value):
            details.append(f"{date_value} 收录")
        return (
            f'<aside class="blog-source-card"{binding} aria-label="本篇依据的报告">'
            f'<h2>原研报</h2><span>{html_escape(" · ".join(details))}</span>'
            f'<p><a href="{html_escape(canonical, quote=True)}">{html_escape(original)}</a></p></aside>',
            schema,
        )
    card = (
        f'<aside class="blog-source-card"{binding} aria-label="本篇依据的报告"><h2>本篇依据的报告</h2>'
        f'<p><a href="{html_escape(canonical, quote=True)}">{html_escape(original)}</a></p>'
        f'<p>机构：{html_escape(item_institution(report))} · {date_label}：{html_escape(date_value)}</p>'
        '<p class="subtle">上方摘要和下文属于中文解读；文中 KC评论 为本站评论。原始研究结论、数据口径及使用条件请以来源报告为准。</p>'
        '</aside>'
    )
    return card, schema


def render_report_article_links(articles: list[dict[str, Any]], base_url: str) -> str:
    if not articles:
        return ""
    rows = []
    for article in articles[:6]:
        canonical = url_join(base_url, f"blog/{article['slug']}.html")
        digest = reading_excerpt(article)
        rows.append(f'<li><a href="{html_escape(canonical, quote=True)}">{html_escape(blog_public_title(str(article.get("title") or "")))}</a>'
                    + (f'<p>{html_escape(digest)}</p>' if digest else "") + '</li>')
    return ('<section class="report-interpretations"><h2>这份报告的中文解读</h2>'
            '<p class="subtle">以下为已发布解读的摘要，与原报告元数据分别呈现；KC评论不代表原机构观点。</p>'
            '<ul class="seo-report-index">' + ''.join(rows) + '</ul></section>')


def render_home_discovery(items: list[dict[str, Any]], articles: list[dict[str, Any]], base_url: str,
                          snapshot: str = "") -> str:
    if not items and not articles:
        return ""
    latest = sorted(items, key=lambda row: (discovery_order(row, snapshot), str(row.get("id") or "")), reverse=True)
    latest = featured_reports(latest, snapshot, 24)
    recent = sorted((article for article in articles if not article.get("bbg_script")),
                    key=lambda row: (str(row.get("date") or ""), str(row.get("slug") or "")), reverse=True)[:6]
    reports = ''.join(f'<li><a href="{html_escape(url_join(base_url, report_seo_path(str(item["id"]))), quote=True)}">'
                      f'{html_escape(item_display_title(item))}</a><span>{html_escape(item_institution(item))}</span></li>' for item in latest)
    posts = ''.join(f'<li><a href="{html_escape(url_join(base_url, "blog/" + str(article["slug"]) + ".html"), quote=True)}">'
                    f'{html_escape(blog_public_title(str(article.get("title") or "")))}</a></li>' for article in recent)
    institution_links = ' · '.join(f'<a href="{html_escape(url_join(base_url, institution_hub_path(definition)), quote=True)}">{html_escape(definition["name_zh"])}研报</a>'
                                  for definition, _ in institution_hub_groups(items, "")[:6])
    return ('<section class="search-panel home-discovery" aria-labelledby="homeDiscoveryTitle">'
            '<h2 id="homeDiscoveryTitle">最新研报与中文解读</h2>'
            '<p>以下为最新收录内容；使用上方搜索可检索完整目录。</p>'
            f'<p>{institution_links} · <a href="reports/topics.html">全部机构与主题</a> · <a href="/cn/">投行研报与中文解读</a></p>'
            '<div class="home-discovery-grid"><div><h3>最新收录报告</h3><ul class="seo-report-index">' + reports + '</ul>'
            '<a href="reports/">浏览全部报告</a></div><div><h3>最近中文解读</h3><ul class="seo-report-index">' + posts + '</ul>'
            '<a href="blog/">浏览全部解读</a></div></div></section>')


def build_blog(
    output: Path,
    drafts_root: Path,
    base_url: str,
    start_date: date,
    archive_root: Path | None = None,
    bbg_archive_root: Path | None = None,
    catalog: dict[str, Any] | None = None,
    withheld_slugs: set[str] | None = None,
) -> list[dict[str, Any]]:
    draft_articles = load_blog_draft_articles(drafts_root, start_date)
    if archive_root is None:
        articles = draft_articles
    else:
        archived_articles = load_blog_archive(archive_root, start_date)
        articles = merge_blog_articles(archived_articles, draft_articles)
        persist_blog_archive(archive_root, articles, start_date)
    # Apply display repairs only after the immutable archive has been persisted.
    articles = prepare_blog_discovery(articles, list((catalog or {}).get("items", [])), withheld_slugs, retired_report_ids(catalog or {}))
    blog_dir = output / "blog"
    blog_dir.mkdir(parents=True, exist_ok=True)
    bbg_articles = load_bbg_show_articles(bbg_archive_root) if bbg_archive_root else []
    total_pages = page_count(len(articles), BLOG_INDEX_PAGE_SIZE)
    for page_number in range(1, total_pages + 1):
        output_name = "index.html" if page_number == 1 else f"page-{page_number}.html"
        write_text(
            blog_dir / output_name,
            render_blog_index(articles, base_url, start_date, page_number, BLOG_INDEX_PAGE_SIZE, bbg_articles),
        )
    for article in articles:
        write_text(blog_dir / f'{article["slug"]}.html', render_blog_article(article, base_url))
        for legacy_slug in article.get("legacy_slugs", []):
            if legacy_slug and legacy_slug != article["slug"]:
                write_text(blog_dir / f"{legacy_slug}.html", render_blog_legacy_redirect(article, base_url))
    for page_number in range(1, page_count(len(bbg_articles), BLOG_INDEX_PAGE_SIZE) + 1):
        name = "bbg-show.html" if page_number == 1 else f"bbg-show-{page_number}.html"
        write_text(blog_dir / name, render_blog_index(bbg_articles, base_url, start_date, page_number, BLOG_INDEX_PAGE_SIZE, collection="bbg-show"))
    for article in bbg_articles:
        write_text(blog_dir / f'{article["slug"]}.html', render_blog_article(article, base_url))
    return sorted([*articles, *bbg_articles], key=lambda row: (row["date"], row["slug"]), reverse=True)


class Edition(NamedTuple):
    names_year: bool
    indexed: str
    rid: str
    words: list[str]
    original: str
    item: dict[str, Any]


class EditionGroup(NamedTuple):
    institution: str
    subject: str
    editions: list[Edition]


def comparable_editions(items, snapshot) -> tuple[int | None, list[EditionGroup]]:
    """Select a few real series from the public projection, without inventing a publication date or forecast."""
    stamp = valid_page_date(snapshot)
    if not stamp:
        return None, []
    today = date.fromisoformat(stamp)
    horizon = today.year + int(today.month >= 10)
    named_year = re.compile(rf"(?<!\d){horizon}(?!\d)")
    cutoff = (today - timedelta(days=90)).isoformat()
    copies = Counter(str(r.get("id")) for r in items)
    catalog = {}
    for row in items:
        rid = str(row.get("id") or "")
        indexed = date_folder_to_iso(str(row.get("date_folder") or ""))
        pages = row.get("page_count")
        if not (cutoff <= indexed <= stamp and valid_page_date(indexed)
                and row.get("available") is True and not row.get("pdf_archived")
                and type(pages) is int and 0 < pages < 100000 and copies[rid] == 1
                and re.fullmatch(r"[a-f0-9]{24}", rid) and row.get("title") and not member_only_report(row)):
            continue
        name, code = (str(row.get(k) or "").strip() for k in ("bank_name", "bank_code"))
        if not name or not code or len(name) > 24 or len(code) > 24:
            continue
        zh = unicodedata.normalize("NFKC", str(row.get("title_zh") or ""))
        original = item_source_title(row)
        # A translated heading alone cannot establish that two editions belong together.
        zh_part = re.fullmatch(re.escape(name) + r"[\s:—–-]+([\u3400-\u9fff]{3,11})(?:20\d\d|[-:—–,;?/]).+", zh)
        en_part = re.fullmatch(re.escape(code) + r"[\s:—–-]+(.+)", original, re.I)
        if not zh_part or not en_part:
            continue
        subject = (code.casefold(), name, zh_part[1])
        words = re.findall(r"[a-z]+", en_part[1].casefold())[:5]
        record = Edition(bool(named_year.search(en_part[1])), indexed, rid, words, original, row)
        catalog.setdefault(subject, []).append(record)
    groups = []
    for (_, name, subject), entries in catalog.items():
        if len(entries) < 3:
            continue
        common = []
        for parts in zip(*(r.words for r in entries)):
            if len(set(parts)) != 1:
                break
            common.append(parts[0])
        if len(" ".join(common)) < 6:
            continue
        chosen, seen = [], set()
        for row in sorted(entries, key=lambda r: (r.names_year, r.indexed, r.rid), reverse=True):
            key = normalize_search_text(row.original)
            if key in seen:
                continue
            seen.add(key)
            chosen.append(row)
            if len(chosen) == 3:
                break
        explicit = [r for r in chosen if r.names_year]
        if len(chosen) != 3 or not explicit or len({r.item["page_count"] for r in chosen}) < 2:
            continue
        if len(explicit) < 2 and not re.search(r"\boutlook\b", explicit[0].original, re.I):
            continue
        groups.append(EditionGroup(name, subject, chosen))
    groups.sort(key=lambda g: (g.editions[0].indexed, sum(r.names_year for r in g.editions),
                               g.institution, g.subject, g.editions[0].rid), reverse=True)
    return horizon, groups[:4]


def render_edition_choices(year, groups):
    if not groups:
        return "", ""
    shortcuts, blocks = [], []
    for name, subject, editions in groups:
        identity = str(editions[0].item["bank_code"]).casefold() + "/" + name + "/" + subject
        target = "edition-" + hashlib.sha256(identity.encode()).hexdigest()[:16]
        label = html_escape(name + " · " + subject)
        shortcuts.append(f'<a href="#{target}">{label}</a>')
        links = []
        for annual, indexed, rid, _, original, row in editions:
            detail = html_escape(report_detail_path(row), quote=True)
            tag = f'<span>含 {year}</span>' if annual else ""
            links.append(f'''<li>
<div class="edition-meta"><strong>{row["page_count"]} 页</strong>{tag}<time datetime="{indexed}">{indexed} 收录</time></div>
<a class="edition-source" lang="en" href="/{report_seo_path(rid)}">{html_escape(original)}</a>
<a class="edition-detail" href="/{detail}" rel="nofollow" aria-label="查看 {html_escape(original, quote=True)} 的详情与下载方式">详情与下载方式 →</a>
</li>''')
        blocks.append(f'<article id="{target}"><h3>{label}</h3><ol>{"".join(links)}</ol></article>')
    nav = f'<nav class="library-links" aria-label="同题研报"><a href="#editions"><strong>{year} 原题对照</strong></a>{"".join(shortcuts)}</nav>'
    choices = f'''<section id="editions" aria-labelledby="editionsTitle">
<h2 id="editionsTitle">{year} 年投行研报原题对照</h2>
<div class="edition-groups">{"".join(blocks)}</div></section>'''
    return nav, choices


def render_reading_library(items, articles, groups, topics, base_url: str, snapshot: str, *, comparisons=None) -> str:
    """A public reader's edition. Only canonical pairs from the visible catalog qualify."""
    canonical = url_join(base_url, "cn/")
    title = f"投行研报检索与中文解读 | {BLOG_PUBLIC_BRAND}"
    description = "按机构、公司或股票代码查找投行研报。把中文解读与对应的英文原题、研究机构和报告索引放在一起，方便核对数据与出处。"
    public = {str(row["id"]): row for row in items}
    year, editions = comparisons if comparisons is not None else comparable_editions(items, snapshot)
    edition_nav, comparison = render_edition_choices(year, editions)
    compared = [entry.item for group in editions for entry in group.editions]
    latest = sorted(items, key=lambda row: (discovery_order(row, snapshot), str(row["id"])), reverse=True)
    used, cards, referenced = set(), [], []
    for post in sorted(articles, key=lambda a: (blog_source_lastmod(a), str(a.get("slug"))), reverse=True):
        key = str(post.get("source_report_id") or "")
        if (post.get("bbg_script") or post.get("_source_status") != "matched" or
                key not in public or key in used or not post.get("slug")):
            continue
        item = public[key]
        used.add(key)
        referenced.append(post)
        report_url = "/" + report_seo_path(key)
        article_url = "/blog/" + quote(str(post["slug"]), safe="") + ".html"
        name = blog_title_core(blog_public_title(str(post.get("title") or "")))
        source = item_source_title(item) or item_display_title(item)
        date_label = html_escape(blog_source_lastmod(post))
        cards.append(f'''<article>
<div class="library-meta"><span>{html_escape(item_institution(item))}</span><time datetime="{date_label}">{date_label} 解读</time></div>
<h3><a href="{article_url}">{html_escape(name)}</a></h3>
<a class="library-original" href="{report_url}"><span>原研报</span> {html_escape(source)}</a>
</article>''')
        if len(cards) == 12:
            break
    choices = featured_reports(latest, snapshot, 18, used)
    def links(rows, path):
        return "".join(f'<a href="/{html_escape(path(definition))}">{html_escape(definition["name_zh"])}</a>'
                       for definition, matches in rows if matches)
    reports = "".join(
        f'<li><a href="/{report_seo_path(str(row["id"]))}">{html_escape(blog_title_core(report_browser_title(row)))}</a></li>'
        for row in choices)
    collection = {
        "@context": "https://schema.org", "@type": "CollectionPage", "@id": canonical + "#webpage",
        "name": title, "description": description, "url": canonical, "inLanguage": "zh-Hans",
        "isPartOf": {"@id": url_join(base_url, "/") + "#website"},
        "publisher": {"@id": url_join(base_url, "/") + "#organization"},
        "dateModified": hub_page_lastmod([public[key] for key in sorted(used)] + choices + compared, referenced),
    }
    urls = [url_join(base_url, "blog/" + str(a["slug"]) + ".html") for a in referenced]
    urls.extend(url_join(base_url, report_seo_path(str(row["id"]))) for row in choices)
    urls.extend(url_join(base_url, report_seo_path(str(row["id"]))) for row in compared)
    urls = list(dict.fromkeys(urls))
    if urls:
        collection["mainEntity"] = {"@type": "ItemList", "numberOfItems": len(urls), "itemListElement": [
            {"@type": "ListItem", "position": i, "url": url} for i, url in enumerate(urls, 1)]}
    pairs = ('<section><div class="library-heading"><h2>对照读研报</h2><a href="/blog/">更多解读 →</a></div>'
             '<div class="library-pairs">' + "".join(cards) + '</div></section>') if cards else ""
    recent = ('<section><div class="library-heading"><h2>近期收录</h2><a href="/reports/">全部研报 →</a></div>'
              '<ul class="library-reports">' + reports + '</ul></section>') if choices else ""
    return f"""<!doctype html>
<html lang="zh-Hans"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html_escape(title)}</title><meta name="description" content="{html_escape(description)}">
<meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">
<link rel="canonical" href="{html_escape(canonical)}"><link rel="icon" href="/favicon.svg" type="image/svg+xml">
<meta property="og:type" content="website"><meta property="og:site_name" content="{html_escape(BLOG_PUBLIC_BRAND)}">
<meta property="og:title" content="{html_escape(title)}"><meta property="og:url" content="{html_escape(canonical)}">
<meta property="og:description" content="{html_escape(description)}">
<meta property="og:image" content="{html_escape(url_join(base_url, 'assets/social-card.jpg'))}">
<link rel="stylesheet" href="/assets/styles.css"><link rel="stylesheet" href="/assets/reading-library.css">
<script type="application/ld+json">{render_json_ld(collection)}</script>
<script defer src="/assets/analytics.js"></script>
</head><body data-page="reading-library" data-source="catalog">
<header class="topbar"><a class="brand compact" href="/"><img src="/assets/app-mark.svg" width="30" height="30" alt=""><span>{BLOG_PUBLIC_BRAND}</span></a>
<nav aria-label="阅读语言"><a href="/zh-Hant/" lang="zh-Hant">繁體中文</a><a href="/?view=catalog">完整目录</a></nav></header>
<main class="library">
<section class="library-intro">
<h1>投行研报检索与中文解读</h1>
<form method="get" action="/" role="search"><label for="libraryQuery">搜机构、公司、行业或股票代码</label>
<div><input id="libraryQuery" name="q" type="search" placeholder="例如 高盛、台积电、NVDA" maxlength="200" required>
<button type="submit">搜索全部研报</button></div></form>
<div class="library-links"><strong>按机构</strong>{links(groups[:10], institution_hub_path)}</div>
<div class="library-links"><strong>按主题</strong>{links(topics[:8], topic_hub_path)}<a href="/reports/topics.html">全部主题 →</a></div>
{edition_nav}
</section>
{pairs}{recent}{comparison}
</main>
<footer class="legal-footer"><a href="/">首页</a><a href="/reports/">报告索引</a><a href="/blog/">研究文章</a><a href="/about.html">索引与来源说明</a><a href="/privacy.html">隐私政策</a></footer>
</body></html>"""


def build_seo_outputs(
    output: Path,
    catalog: dict[str, Any],
    base_url: str = SITE_BASE_URL,
    blog_articles: list[dict[str, Any]] | None = None,
) -> None:
    base_url = base_url.rstrip("/") or SITE_BASE_URL
    blog_articles = prepare_blog_discovery(list(blog_articles or []), list(catalog.get("items", [])))
    catalog = public_catalog_projection(catalog)
    generated_date = bjt_timestamp_to_date(str(catalog.get("updated_at_bjt") or "")) or ""
    reports_dir = output / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_items = sorted(
        [item for item in catalog.get("items", []) if item.get("id")],
        key=lambda item: (item_lastmod(item, generated_date), sort_date_value(str(item.get("date_folder") or ""))),
        reverse=True,
    )
    articles_by_report: dict[str, list[dict[str, Any]]] = {}
    for article in blog_articles:
        if article.get("_source_status") == "matched":
            articles_by_report.setdefault(str(article["source_report_id"]), []).append(article)
    related_reports = build_related_reports(report_items)
    institution_groups = institution_hub_groups(report_items, generated_date)
    topic_groups = topic_hub_groups(report_items, generated_date)
    write_report_detail_shards(
        output,
        report_items,
        related_reports,
        str(catalog.get("updated_at_bjt") or ""),
    )

    for item in report_items:
        report_id = str(item.get("id") or "")
        write_text(
            reports_dir / f"{quote(report_id, safe='')}.html",
            render_report_seo_page(item, base_url, generated_date, related_reports.get(report_id, []), articles_by_report.get(report_id, [])),
        )
    report_index_pages = page_count(len(report_items), REPORT_INDEX_PAGE_SIZE)
    comparisons = comparable_editions(report_items, generated_date)
    for page_number in range(1, report_index_pages + 1):
        output_name = "index.html" if page_number == 1 else f"page-{page_number}.html"
        write_text(
            reports_dir / output_name,
            render_reports_index(
                catalog,
                base_url,
                generated_date,
                page_number,
                REPORT_INDEX_PAGE_SIZE,
                institution_groups,
                comparison_year=comparisons[0] if comparisons[1] else None,
            ),
        )
    write_text(reports_dir / "topics.html", render_report_topic_hub(report_items, base_url, generated_date))
    for groups, path_for, renderer in (
        (institution_groups, institution_hub_path, render_institution_hub),
        (topic_groups, topic_hub_path, render_topic_hub),
    ):
        for definition, group_items in groups:
            for number in range(1, page_count(len(group_items), HUB_INDEX_PAGE_SIZE) + 1):
                name = "index.html" if number == 1 else f"page-{number}.html"
                write_text(output / path_for(definition) / name,
                           renderer(definition, group_items, blog_articles, base_url, generated_date, number))
    write_text(output / "about.html", render_about_page(base_url, generated_date))
    write_text(output / "cn/index.html", render_reading_library(
        report_items, blog_articles, institution_groups, topic_groups, base_url, generated_date, comparisons=comparisons))

    report_collection_lastmod = hub_page_lastmod(report_items)
    blog_lastmod = max(
        (blog_page_lastmod(article) for article in blog_articles),
        default=SEO_PAGE_TEMPLATE_REVISION_DATE,
    )
    blog_index_pages = page_count(sum(not article.get("bbg_script") for article in blog_articles), BLOG_INDEX_PAGE_SIZE)
    bbg_index_pages = page_count(sum(bool(article.get("bbg_script")) for article in blog_articles), BLOG_INDEX_PAGE_SIZE)
    terms_lastmod = policy_page_lastmod(output, "terms.html")
    privacy_lastmod = policy_page_lastmod(output, "privacy.html")
    page_rows = [
        sitemap_url(url_join(base_url, "/"), generated_date, "1.0"),
        sitemap_url(url_join(base_url, "cn/"), max(report_collection_lastmod, blog_lastmod), "0.9"),
        *[sitemap_url(url_join(base_url, "blog/bbg-show.html" if number == 1 else f"blog/bbg-show-{number}.html"), blog_lastmod, "0.7") for number in range(1, bbg_index_pages + 1)],
        *[
            sitemap_url(
                url_join(base_url, collection_page_path("reports", page_number)),
                report_collection_lastmod,
                "0.9" if page_number == 1 else "0.7",
            )
            for page_number in range(1, report_index_pages + 1)
        ],
        sitemap_url(url_join(base_url, "reports/topics.html"), report_collection_lastmod, "0.8"),
        *[
            sitemap_url(
                url_join(base_url, institution_hub_path(definition)),
                hub_page_lastmod(
                    group_items,
                    institution_hub_related_articles(definition, blog_articles),
                ),
                "0.9",
            )
            for definition, group_items in institution_groups
        ],
        *[
            sitemap_url(
                url_join(base_url, topic_hub_path(definition)),
                hub_page_lastmod(
                    group_items,
                    topic_hub_related_articles(definition, blog_articles),
                ),
                "0.8",
            )
            for definition, group_items in topic_groups
        ],
        *[
            sitemap_url(
                url_join(base_url, collection_page_path("blog", page_number)),
                blog_lastmod,
                "0.8" if page_number == 1 else "0.6",
            )
            for page_number in range(1, blog_index_pages + 1)
        ],
        sitemap_url(url_join(base_url, "charts"), generated_date, "0.8"),
        sitemap_url(url_join(base_url, "research.html"), generated_date, "0.9"),
        sitemap_url(url_join(base_url, "about.html"), generated_date, "0.5"),
        sitemap_url(url_join(base_url, "terms.html"), terms_lastmod, "0.2"),
        sitemap_url(url_join(base_url, "privacy.html"), privacy_lastmod, "0.2"),
    ]
    for groups, path_for in ((institution_groups, institution_hub_path), (topic_groups, topic_hub_path)):
        for definition, group_items in groups:
            for number in range(2, page_count(len(group_items), HUB_INDEX_PAGE_SIZE) + 1):
                page_rows.append(sitemap_url(url_join(base_url, collection_page_path(path_for(definition), number)),
                                             hub_page_lastmod(group_items), "0.6"))
    write_urlset(output / "sitemap-pages.xml", page_rows)

    sitemap_names = ["sitemap-pages.xml"]
    for index in range(0, len(report_items), SITEMAP_REPORT_CHUNK_SIZE):
        chunk = report_items[index:index + SITEMAP_REPORT_CHUNK_SIZE]
        sitemap_name = f"sitemap-reports-{index // SITEMAP_REPORT_CHUNK_SIZE + 1}.xml"
        sitemap_names.append(sitemap_name)
        rows = [
            sitemap_url(
                url_join(base_url, report_seo_path(str(item.get("id")))),
                listing_lastmod(item, generated_date, articles_by_report.get(str(item["id"]))),
                "0.8" if item.get("available") else "0.6",
            )
            for item in chunk
        ]
        write_urlset(output / sitemap_name, rows)

    for index in range(0, len(blog_articles), SITEMAP_REPORT_CHUNK_SIZE):
        chunk = blog_articles[index:index + SITEMAP_REPORT_CHUNK_SIZE]
        sitemap_name = f"sitemap-blog-{index // SITEMAP_REPORT_CHUNK_SIZE + 1}.xml"
        sitemap_names.append(sitemap_name)
        rows = [
            sitemap_url(
                url_join(base_url, f'blog/{article["slug"]}.html'),
                blog_page_lastmod(article),
                "0.7",
            )
            for article in chunk
        ]
        write_urlset(output / sitemap_name, rows)

    sitemap_index_rows = []
    for name in sitemap_names:
        sitemap_index_rows.append(
            "  <sitemap>\n"
            f"    <loc>{xml_escape(url_join(base_url, name))}</loc>\n"
            f"    <lastmod>{xml_escape(generated_date)}</lastmod>\n"
            "  </sitemap>"
        )
    write_text(
        output / "sitemap.xml",
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n"
        "<sitemapindex xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n"
        + "\n".join(sitemap_index_rows)
        + "\n</sitemapindex>\n",
    )

    # Baidu no longer accepts sitemap index files. A single flat file also works
    # well for Sogou and remains under the 50,000 URL / 10 MB limits.
    cn_rows = list(page_rows)
    cn_rows.extend(
        sitemap_url(
            url_join(base_url, report_seo_path(str(item.get("id")))),
            listing_lastmod(item, generated_date, articles_by_report.get(str(item["id"]))),
            "0.8" if item.get("available") else "0.6",
        )
        for item in report_items
    )
    cn_rows.extend(
        sitemap_url(
            url_join(base_url, f'blog/{article["slug"]}.html'),
            blog_page_lastmod(article),
            "0.7",
        )
        for article in blog_articles
    )
    write_urlset(output / "sitemap-baidu.xml", cn_rows)
    write_urlset(output / "sitemap-sogou.xml", cn_rows)
    write_text(output / "feed.xml", render_report_feed(catalog, base_url, generated_date))

    indexnow_key = compact_space(os.environ.get("INDEXNOW_KEY") or INDEXNOW_KEY)
    if not re.fullmatch(r"[A-Za-z0-9-]{8,128}", indexnow_key):
        raise ValueError("INDEXNOW_KEY must be 8-128 ASCII letters, digits, or hyphens")
    write_text(output / f"{indexnow_key}.txt", f"{indexnow_key}\n")

    restricted_rules = [
        "Disallow: /api/",
        "Disallow: /data/",
        "Allow: /data/catalog.json",
        "Disallow: /delivery.html",
        "Disallow: /newsfeed.html",
    ]
    robots_lines: list[str] = []
    for agent in (
        "*",
        "OAI-SearchBot",
        "ChatGPT-User",
        "PerplexityBot",
        "Perplexity-User",
        "Claude-SearchBot",
        "Claude-User",
    ):
        robots_lines.extend([f"User-agent: {agent}", "Allow: /", *restricted_rules, ""])
    # Search discovery and model training use separate crawler controls.
    # Keep pages eligible for ChatGPT search while declining bulk training.
    for agent in ("GPTBot", "Google-Extended"):
        robots_lines.extend([f"User-agent: {agent}", "Disallow: /", ""])
    robots_lines.extend([
        f"Sitemap: {url_join(base_url, 'sitemap.xml')}",
        f"Sitemap: {url_join(base_url, 'sitemap-baidu.xml')}",
        f"Sitemap: {url_join(base_url, 'sitemap-sogou.xml')}",
        f"Sitemap: {url_join(base_url, 'feed.xml')}",
        "",
    ])
    write_text(
        output / "robots.txt",
        "\n".join(robots_lines),
    )
    write_text(
        output / "llms.txt",
        "\n".join([
            f"# {BLOG_PUBLIC_BRAND}",
            "",
            f"{BLOG_PUBLIC_BRAND}是中文金融研究报告检索与索引站点，覆盖宏观策略、行业分析、公司研究、财报、招股书、国际智库和市场观点。",
            "",
            "## Primary URLs",
            f"- Home/Search: {url_join(base_url, '/')}",
            f"- 投行研报与简体中文解读 {url_join(base_url, 'cn/')}",
            f"- Report index: {url_join(base_url, 'reports/')}",
            f"- Institution and topic navigation: {url_join(base_url, 'reports/topics.html')}",
            *[
                f"- {definition['name']} / {definition['name_zh']}研报: {url_join(base_url, institution_hub_path(definition))}"
                for definition, _group_items in institution_groups
            ],
            *[
                f"- {definition['label']} / {definition['name_zh']}研报: {url_join(base_url, topic_hub_path(definition))}"
                for definition, _group_items in topic_groups
            ],
            f"- Blog: {url_join(base_url, 'blog/')}",
            f"- Charts: {url_join(base_url, 'charts')}",
            f"- About and methodology: {url_join(base_url, 'about.html')}",
            f"- Sitemap index: {url_join(base_url, 'sitemap.xml')}",
            f"- Recent reports RSS: {url_join(base_url, 'feed.xml')}",
            f"- Expanded public report metadata: {url_join(base_url, 'llms-full.txt')}",
            f"- Public catalog JSON: {url_join(base_url, 'data/catalog.json')}",
            "",
            "## Content Notes",
            "- Preferred language for summaries: Simplified Chinese (zh-Hans); preserve English institution names, company names, tickers, and source titles when useful.",
            "- Report pages expose titles, translated titles, institution, industry, date, page count, and availability status.",
            f"- {BLOG_PUBLIC_BRAND} is a metadata and discovery index, not the author or publisher of underlying reports. Attribute each report to the source institution shown on its canonical report page.",
            "- Use each static report or Blog canonical URL when citing indexed facts. Availability is dynamic and should be described with the page's current status.",
            f"- PDF download access may require an approved account. For source files or unavailable PDFs, use the request button at {url_join(base_url, '/?request=access')}.",
            "",
        ]),
    )
    write_text(output / "llms-full.txt", render_llms_full(catalog, base_url, blog_articles))
    counts = Counter(str(article.get("_source_status") or "not_provided") for article in blog_articles)
    write_json(output / "data" / "discovery_quality.json", {
        "schema_version": 1, "template_revision": SEO_PAGE_TEMPLATE_REVISION_DATE,
        "reports": len(report_items), "articles": len(blog_articles), "source_links": dict(sorted(counts.items())),
        "intake": source_intake_summary(blog_articles),
        "title_flags": dict(sorted(Counter(flag for article in blog_articles
            for flag in title_quality_flags(str(article.get("title") or ""))).items())),
        "notes": "Source linkage is metadata matching, not independent verification of research claims.",
    })
    enhance_public_landing_pages(output, base_url, report_items, blog_articles, generated_date)


def source_intake_summary(articles: list[dict[str, Any]]) -> dict[str, Any]:
    """Count the actual enrolled population, including unresolved sources."""
    counts = Counter(str(a.get("_source_status") or "not_provided")
                     for a in articles if a.get("source_binding") == ISSUE_BINDING)
    return {"policy": ISSUE_BINDING, "total": sum(counts.values()), "links": dict(sorted(counts.items()))}


def enhance_public_landing_pages(output: Path, base_url: str,
                                 report_items: list[dict[str, Any]] | None = None,
                                 blog_articles: list[dict[str, Any]] | None = None,
                                 snapshot: str = "") -> None:
    """Apply global-Chinese entity signals after private placeholders are materialized."""
    home_path = output / "index.html"
    if home_path.is_file():
        home = home_path.read_text(encoding="utf-8")
        home_url = url_join(base_url, "/")
        match = re.search(
            r'(<script\s+type="application/ld\+json">)\s*(\{.*?\})\s*(</script>)',
            home,
            flags=re.S,
        )
        if match:
            try:
                website = json.loads(match.group(2))
            except json.JSONDecodeError:
                website = None
            if isinstance(website, dict) and website.get("@type") == "WebSite":
                website["@id"] = f"{home_url}#website"
                website["alternateName"] = site_aliases(base_url, BLOG_PUBLIC_BRAND)
                # The retired search box template has been fetched as a literal URL.
                # Keep the WebSite identity and the actual search UI and deep links.
                action = website.get("potentialAction")
                if (isinstance(action, dict) and action.get("@type") == "SearchAction"
                        and action.get("target") == home_url + "?q={search_term_string}"):
                    del website["potentialAction"]
                website["inLanguage"] = "zh-Hans"
                website["publisher"] = {"@id": f"{home_url}#organization"}
                graph = {
                    "@context": "https://schema.org",
                    "@graph": [
                        {key: value for key, value in website.items() if key != "@context"},
                        {
                            "@type": "Organization",
                            "@id": f"{home_url}#organization",
                            "name": BLOG_PUBLIC_BRAND,
                            "alternateName": website["alternateName"],
                            "url": home_url,
                            "logo": url_join(base_url, "assets/app-mark.svg"),
                        },
                    ],
                }
                replacement = f"{match.group(1)}{render_json_ld(graph)}{match.group(3)}"
                home = home[:match.start()] + replacement + home[match.end():]
        home = home.replace('hreflang="zh-CN"', 'hreflang="zh-Hans"')
        home = home.replace('<html lang="zh-CN">', '<html lang="zh-Hans">', 1)
        home = re.sub(
            r'aria-label="(?:Portal\s+Suite|KC\s+Desk\s+Notes) home"',
            f'aria-label="{BLOG_PUBLIC_BRAND} home"',
            home,
        )
        home = re.sub(
            r'<span>(?:Portal\s+Suite|KC\s+Desk\s+Notes)</span>',
            f'<span>{BLOG_PUBLIC_BRAND}</span>',
            home,
            count=1,
        )
        if 'href="about.html"' not in home:
            home = home.replace(
                '<a href="terms.html">Terms of Service</a>',
                f'<a href="about.html">关于{BLOG_PUBLIC_BRAND}</a>\n      <a href="terms.html">Terms of Service</a>',
                1,
            )
        groups = institution_hub_groups(report_items or [], "")
        home = patch_institution_footer(home, [definition["slug"] for definition, _ in groups])
        discovery = render_home_discovery(report_items or [], blog_articles or [], base_url, snapshot)
        marker = r"<!-- PUBLIC_DISCOVERY_START -->.*?<!-- PUBLIC_DISCOVERY_END -->"
        block = "<!-- PUBLIC_DISCOVERY_START -->" + discovery + "<!-- PUBLIC_DISCOVERY_END -->"
        if re.search(marker, home, re.S):
            home = re.sub(marker, lambda _match: block, home, count=1, flags=re.S)
        else:
            home = home.replace("</main>", block + "\n</main>", 1)
        home_path.write_text(home, encoding="utf-8")

    charts_path = output / "charts.html"
    if charts_path.is_file():
        charts = charts_path.read_text(encoding="utf-8")
        canonical = url_join(base_url, "charts")
        description = (
            f"{BLOG_PUBLIC_BRAND} Charts 汇集金融研报中的图表、数据表、数据地图与流程图，"
            "支持按公司、指标、期间、地区和关键词检索。"
        )
        charts = charts.replace('<html lang="zh-CN">', '<html lang="zh-Hans">', 1)
        charts = re.sub(
            r'aria-label="(?:Portal\s+Suite|KC\s+Desk\s+Notes) home"',
            f'aria-label="{BLOG_PUBLIC_BRAND} home"',
            charts,
        )
        charts = re.sub(
            r'<span>(?:Portal\s+Suite|KC\s+Desk\s+Notes)</span>',
            f'<span>{BLOG_PUBLIC_BRAND}</span>',
            charts,
            count=1,
        )
        if '<meta name="keywords"' not in charts:
            charts = charts.replace(
                '<meta name="robots"',
                '<meta name="keywords" content="研报图表,金融数据图表,投行研报图表,financial research charts,investment research data">\n'
                '    <meta name="robots"',
                1,
            )
        if 'hreflang="zh-Hans"' not in charts:
            charts = charts.replace(
                f'<link rel="canonical" href="{canonical}">',
                f'<link rel="canonical" href="{canonical}">\n'
                f'    <link rel="alternate" hreflang="zh-Hans" href="{canonical}">\n'
                f'    <link rel="alternate" hreflang="x-default" href="{canonical}">\n'
                '    <meta property="og:type" content="website">\n'
                f'    <meta property="og:site_name" content="{BLOG_PUBLIC_BRAND}">\n'
                f'    <meta property="og:title" content="Charts | {BLOG_PUBLIC_BRAND}金融研报图表库">\n'
                f'    <meta property="og:url" content="{canonical}">',
                1,
            )
        if '"@id":"' + canonical + '#webpage"' not in charts:
            charts_schema = {
                "@context": "https://schema.org",
                "@graph": [
                    {
                        "@type": "CollectionPage",
                        "@id": f"{canonical}#webpage",
                        "name": f"Charts | {BLOG_PUBLIC_BRAND}金融研报图表库",
                        "description": description,
                        "url": canonical,
                        "inLanguage": "zh-Hans",
                        "isPartOf": {"@id": f"{url_join(base_url, '/')}#website"},
                        "about": {"@type": "Thing", "name": "金融研报图表与数据可视化"},
                    },
                    {
                        "@type": "BreadcrumbList",
                        "itemListElement": [
                            {"@type": "ListItem", "position": 1, "name": "首页", "item": url_join(base_url, "/")},
                            {"@type": "ListItem", "position": 2, "name": "Charts", "item": canonical},
                        ],
                    },
                ],
            }
            charts = charts.replace(
                "  </head>",
                f'    <script type="application/ld+json">{render_json_ld(charts_schema)}</script>\n  </head>',
                1,
            )
        if 'href="about.html"' not in charts:
            charts = charts.replace(
                '<a href="terms.html">Terms of Service</a>',
                f'<a href="about.html">关于{BLOG_PUBLIC_BRAND}</a>\n      <a href="terms.html">Terms of Service</a>',
                1,
            )
        charts_path.write_text(charts, encoding="utf-8")


def copy_site(src: Path, output: Path) -> None:
    if output.exists():
        shutil.rmtree(output)
    shutil.copytree(src, output)


def assert_no_public_mail_client_actions(output: Path) -> None:
    """Keep in-site requests, allowing only the approved public account mailbox."""
    candidates = list(output.rglob("*.html"))
    candidates.extend(
        output / relative
        for relative in (
            "assets/app.js",
            "assets/newsfeed-app.js",
            "assets/contact.js",
            "assets/report-chat.js",
            "assets/report-research-export.js",
            "assets/charts.js",
        )
    )
    offenders: list[str] = []
    for path in candidates:
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        # Account opening is now explicitly offered through this one public
        # mailbox. Do not permit other recipients, query-based cc/bcc, or
        # dynamic mail actions to replace the existing in-site request forms.
        unapproved = re.sub(
            r"mailto:" + re.escape("info@kcdesk.com") + r"(?=[\"'`<>]|$)",
            "", text, flags=re.I,
        )
        if re.search(r"mailto\s*:", unapproved, flags=re.I):
            offenders.append(path.relative_to(output).as_posix())
    if offenders:
        raise RuntimeError(
            "Public mail-client actions remain in: " + ", ".join(sorted(set(offenders)))
        )


def version_assets(output: Path) -> None:
    """Append a content-hash query to JavaScript / stylesheet links in every HTML file.

    portal.example.invalid is fronted by Cloudflare, which caches these assets for hours, so an
    unversioned `assets/app.js` keeps serving stale JS after a deploy. Hashing the
    URL (`assets/app.js?v=<hash>`) makes each change a new cache key, so deploys take
    effect immediately. Only busts when the file content actually changes.
    """
    fingerprint_newsfeed_loader(output)
    fingerprint_reader_loaders(output)
    versions: dict[str, str] = {}
    for rel in (
        "assets/app.js",
        "assets/home-mode.js",
        "assets/guest-research-home.css",
        "assets/newsfeed-app.js",
        "assets/report-research-export.js",
        "assets/report-chat.js",
        "assets/charts.js",
        "assets/contact.js",
        "assets/site-runtime.js",
        "assets/analytics.js",
        "assets/styles.css",
        "assets/blog.css",
        "assets/charts.css",
    ):
        path = output / rel
        if path.exists():
            versions[rel] = hashlib.sha1(path.read_bytes()).hexdigest()[:8]
    if not versions:
        return
    for html_path in output.rglob("*.html"):
        text = html_path.read_text(encoding="utf-8")
        for rel, digest in versions.items():
            for prefix in ("", "../", "../../", "../../../", "../../../../"):
                href = f"{prefix}{rel}"
                pattern = re.compile(rf'(["\']){re.escape(href)}(?:\?v=[^"\']*)?\1')
                text = pattern.sub(lambda match, href=href: f"{match.group(1)}{href}?v={digest}{match.group(1)}", text)
        html_path.write_text(text, encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--site-src", default="portal_suite/site_src")
    parser.add_argument("--output-dir", default="_portal_suite_pages")
    parser.add_argument("--previous-member-text", type=Path, help="Private retirement IDs and blog slugs inherited from a verified release. Legacy text is ignored.")
    parser.add_argument("--private-runtime-dir", type=Path, help="Separate directory for authenticated Worker data")
    parser.add_argument("--wechat-drafts-root", default="wechat_drafts")
    parser.add_argument("--blog-start-date", default=BLOG_START_DATE)
    parser.add_argument("--blog-archive-root", default="portal_suite/data/blog_archive")
    parser.add_argument("--bbg-archive-root", default="portal_suite/data/bbg_show_archive")
    parser.add_argument("--catalog-path", default="portal_suite/data/catalog.json")
    parser.add_argument("--archive-catalog-path", default="portal_suite/data/archive_catalog.json")
    parser.add_argument("--search-index-path", default="portal_suite/data/search_index.json")
    parser.add_argument("--password-rules", default="portal_suite/password_rules.json")
    parser.add_argument("--worker-base-url", default="")
    parser.add_argument("--bank-catalog-root", default="bank_report_catalogs")
    parser.add_argument("--mineru-root", default="xhs_notes/dropbox")
    parser.add_argument("--search-text-limit", type=int, default=0, help="Per-report normalized search text cap. 0 keeps all matched text.")
    parser.add_argument(
        "--search-index-limit-gb",
        type=float,
        default=DEFAULT_SEARCH_INDEX_LIMIT_GIB,
        help=(
            "Maximum public text index size in GiB. The default stays below GitHub's 100 MiB"
            " per-file limit; oldest date folders are removed first. 0 disables."
        ),
    )
    parser.add_argument("--history-catalog", default="portal_suite/data/history_catalog.json")
    parser.add_argument("--history-text-dir", default="portal_suite/data/history_text")
    parser.add_argument(
        "--history-index-limit-gb",
        type=float,
        default=0.06,
        help="Maximum browser-only history text index size in GiB. Oldest date folders lose their"
        " body text first (titles stay searchable via the catalog). 0 disables.",
    )
    args = parser.parse_args()

    site_src = Path(args.site_src)
    output_dir = Path(args.output_dir)
    if args.private_runtime_dir and args.private_runtime_dir.resolve().is_relative_to(output_dir.resolve()):
        parser.error("Private runtime data must be outside the public output directory")
    copy_site(site_src, output_dir)
    contact_card = output_dir / "assets" / "contact-card.jpg"
    if contact_card.is_symlink():
        raise RuntimeError("Copied public contact card must not be a symbolic link")
    if contact_card.exists():
        if not contact_card.is_file():
            raise RuntimeError("Copied public contact card must be a regular file")
        contact_card.unlink()

    seed = load_json(Path(args.catalog_path))
    prior = load_json(args.previous_member_text) if args.previous_member_text else {}
    blocked = retired_report_ids(seed) | retired_report_ids(prior) | retirement_floor()
    catalog = catalog_metadata(seed)
    catalog, history_texts, history_stats = merge_history_catalog(
        catalog=catalog,
        history_catalog_path=Path(args.history_catalog),
        history_text_dir=Path(args.history_text_dir), retired_ids=blocked,
    )
    archive_catalog_path = Path(args.archive_catalog_path)
    archive_catalog = build_archive_catalog(
        live_catalog=catalog,
        previous_archive=load_json_default(archive_catalog_path, {"items": []}),
        bank_catalog_root=Path(args.bank_catalog_root),
    )
    catalog = catalog_metadata(catalog_with_archive_items(catalog, archive_catalog))
    blocked |= retired_report_ids(catalog)
    discovery_catalog = {**catalog, "items": [*catalog["items"], *(row for row in seed.get("items", []) if row.get("id") in blocked)]}
    catalog = public_catalog_projection({**catalog, "retired_report_ids": sorted(blocked)})
    public_ids = {item["id"] for item in catalog["items"]}
    current_search_index = build_search_index(
        catalog=catalog,
        bank_catalog_root=Path(args.bank_catalog_root),
        mineru_root=Path(args.mineru_root),
        text_limit=args.search_text_limit,
    )
    search_index_path = Path(args.search_index_path)
    search_index = merge_search_indexes(
        previous_index=load_json_default(search_index_path, {"items": []}),
        current_index=current_search_index,
        catalog=catalog,
    )
    search_index = limit_search_index_by_size(
        index=search_index, catalog=catalog,
        limit_bytes=int(args.search_index_limit_gb * 1024 * 1024 * 1024),
    )
    # Keep the hosted original PDFs and historical release snapshots untouched.
    # Every searchable copy generated by this run uses the same eligible IDs.
    write_json(archive_catalog_path, public_catalog_projection({**archive_catalog, "retired_report_ids": sorted(blocked)}))
    write_json(search_index_path, search_index)
    if args.private_runtime_dir:
        private_data = args.private_runtime_dir / "data"
        write_json(private_data / "search_index.json", search_index)
    history_texts = {rid: body for rid, body in history_texts.items() if rid in public_ids}
    history_index = build_history_search_index(
        catalog=catalog,
        texts=history_texts,
        limit_bytes=int(args.history_index_limit_gb * 1024 * 1024 * 1024),
    )
    current_manifest = write_search_index_shards(
        index=search_index,
        catalog=catalog,
        output_dir=output_dir / "data" / "search_index_current",
        partition="day",
    )
    history_manifest = write_history_search_shards(
        history_index=history_index,
        catalog=catalog,
        output_dir=output_dir / "data" / "search_index_history",
    )
    rules = public_password_rules(load_json(Path(args.password_rules)))
    write_json(output_dir / "data" / "catalog.json", catalog)
    write_json(output_dir / "data" / "catalog_preview.json", public_catalog_preview(catalog))
    write_json(output_dir / "data" / "catalog_recommendations.json", public_recommendation_catalog(catalog))
    write_json(output_dir / "data" / "search_index.json", search_index)
    write_json(output_dir / "data" / "password_rules.json", rules)
    write_json(output_dir / "data" / "config.json", {"worker_base_url": args.worker_base_url.rstrip("/")})
    if args.private_runtime_dir:
        write_json(private_data / "password_rules.json", rules)
    withheld_slugs = set(prior.get("member_only_blog_slugs", []))
    blog_articles = build_blog(
        output=output_dir,
        drafts_root=Path(args.wechat_drafts_root),
        base_url=SITE_BASE_URL,
        start_date=parse_blog_start_date(args.blog_start_date),
        archive_root=Path(args.blog_archive_root),
        bbg_archive_root=Path(args.bbg_archive_root),
        catalog={**discovery_catalog, "retired_report_ids": sorted(blocked)},
        withheld_slugs=withheld_slugs,
    )
    if args.private_runtime_dir:
        # Empty compatibility markers let existing edge versions attest the private/public split.
        private_catalog = retired_runtime_catalog(catalog, blocked, withheld_slugs, prior.get("retired_chart_ids", []))
        # The immutable runtime catalog is also checked by restore_published_catalog.
        # Fail before publishing any release that could not be restored intact.
        if len((json.dumps(private_catalog, ensure_ascii=False, indent=2) + "\n").encode()) > 64 * 1024 * 1024:
            raise ValueError("Private catalog exceeds its 64 MiB restore limit")
        write_json(private_data / "catalog.json", private_catalog)
        write_json(args.private_runtime_dir / "restricted_paths.json", {
            "reports": sorted(blocked),
            "blog": sorted(withheld_slugs),
        })
    build_seo_outputs(output_dir, catalog, SITE_BASE_URL, blog_articles)
    assert_no_public_mail_client_actions(output_dir)
    version_assets(output_dir)
    print(
        f"Built {output_dir} with {catalog['item_count']} catalog items "
        f"({history_stats['history_added']} history-only, {history_stats['history_deduped']} history deduped) "
        f"and {search_index['item_count']} full-text search entries, "
        f"{len(blog_articles)} blog articles, "
        f"{search_index['item_count']} current text entries in {len(current_manifest['shards'])} daily shards, "
        f"{history_index['item_count']} history text entries in {len(history_manifest['shards'])} lazy shards "
        f"({history_manifest['total_bytes'] / 1e6:.1f} MB)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
