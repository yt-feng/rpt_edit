#!/usr/bin/env python3
"""Build branded Chinese translation PDFs from verified report extractions.

Input is the post-MinerU report folders created by the XHS shard workflow:

  xhs_notes/dropbox/<date>/shard_*/<report>/source_mineru.md

The script strips front-matter author/contact blocks and trailing disclosure
appendices, keeps body text plus chart/image references, translates the cleaned
Markdown locally with HyMT, and renders one branded PDF per report. Editorial
article rewrites for public institutions and consulting reports remain separate.
"""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import os
import re
import shutil
import signal
import sys
from pathlib import Path
from typing import Any

import requests

from deepseek_http import deepseek_api_keys_from_env, request_with_key_fallback
from wechat_editorial_output import (
    attributed_excerpt,
    edition_for_report,
    original_report_identity,
    original_report_titles,
    original_report_url,
    original_report_urls,
    write_wechat_edition,
)
from wechat_editorial_binding import BoundArticle, read_bound_article
from wechat_jefferies import SKIP_REASON as JEFFERIES_SKIP_REASON, jefferies_wechat_match
from wechat_account_routing import routing_source_name
from report_extraction_source import has_extraction_source, resolve_extraction_source

try:
    from finalize_outputs import sanitize_text
except Exception:  # pragma: no cover
    def sanitize_text(text: str) -> str:
        return text

try:
    from institution_names import ensure_title_has_institution, infer_institution_name
except Exception:  # pragma: no cover
    def ensure_title_has_institution(title: str, institution: str) -> str:
        title = title.strip()
        institution = institution.strip()
        if institution and not title.startswith(f"{institution}："):
            return f"{institution}：{title}"
        return title

    def infer_institution_name(*_values: Any) -> str:
        return ""

from wechat_title_optimizer import (
    build_filename_title_repair_prompt,
    build_filename_title_translation_prompt,
    decide_filename_anchored_title,
    ensure_publishable_neutral_title,
    extract_title_candidates,
)
from sensitive_content_guard import (
    NOMURA_WECHAT_SKIP_REASON,
    nomura_fixing_title_match,
    sanitize_wechat_stock_language,
    wechat_title_neutrality_issues,
)
from wechat_article_quality import (
    WECHAT_ARTICLE_BLOCKERS,
    WECHAT_EDITOR_SYSTEM_PROMPT,
    audit_wechat_article_markdown,
    compose_wechat_editor_prompt,
    sanitize_wechat_article_markdown,
)

# Maps the institution keys used by fetch_institution_latest_pdfs.py to the Chinese
# names institution_names.infer_institution_name returns, so --exclude-institutions
# can drop whole sources (e.g. rand,brookings) before translating.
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
}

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

try:  # Loaded lazily so --help and cleaning logic work without reportlab installed.
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Image as RLImage
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
except Exception:  # pragma: no cover
    colors = None
    TA_CENTER = None
    A4 = None
    ParagraphStyle = None
    getSampleStyleSheet = None
    cm = None
    pdfmetrics = None
    UnicodeCIDFont = None
    TTFont = None
    RLImage = None
    Paragraph = None
    SimpleDocTemplate = None
    Spacer = None


BRAND = "KC桌面"
PDF_WATERMARK = "KC桌面"
PDF_WATERMARK_COLOR = "#0B3B75"
PDF_FOOTER_DISCLAIMER = (
    "For informational purposes only. Portions may be generated, translated, summarized, or edited with "
    "AI assistance based on source materials and may contain omissions or errors. Please verify independently. "
    "This is not investment, legal, tax, accounting, or other professional advice."
)


DATE_DIR_RE = re.compile(r"^\d{6,8}$")
IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^\)]+)\)")
IMAGE_TOKEN_RE = re.compile(r"\[\[PORTAL_IMAGE_(\d{3})\]\]")
EMAIL_RE = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.I)
PHONE_RE = re.compile(r"(?:\+?\d[\d\s().-]{7,}\d)")
TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$")
AUTHOR_NAME_RE = re.compile(r"^[A-Z][A-Za-z.'-]+(?:\s+[A-Z][A-Za-z.'-]+){1,3}$")
COPYRIGHT_RE = re.compile(r"(?:©|copyright|all rights reserved|no redistribution|without .*written permission)", re.I)
DISCLOSURE_RE = re.compile(
    r"^\s*(?:#+\s*)?(?:"
    r"important disclosures?|disclosure appendix|disclosures?|disclaimer|"
    r"analyst certification|regulatory disclosures?|required disclosures?|"
    r"disclosure section|important disclosure information|"
    r"conflicts? of interest|ratings definitions?|legal entity disclosures?|"
    r"global research disclosures?|distribution of ratings"
    r")\b",
    re.I,
)
DISCLOSURE_BODY_RE = re.compile(
    r"(?:analysts? are compensated|to our readers in|this publication is being distributed|"
    r"registered with the|authorised and regulated|registration granted by sebi|"
    r"investments in securities market are subject to market risks|"
    r"does and seeks to do business with companies covered|"
    r"conflict of interest that could affect the objectivity|"
    r"analyst certification and other important disclosures|"
    r"MS Disclosure Website|investment representative)",
    re.I,
)
NOISE_LINE_RE = re.compile(
    r"(?:global investment research|equity research|research analyst|"
    r"please see important disclosures|continued on (?:the )?next page|"
    r"MS ASIA LIMITED|Industry View|^Attractive$|"
    r"related report:)",
    re.I,
)
PUBLIC_AND_CONSULTING_INSTITUTIONS = {
    "IMF",
    "世界银行",
    "国际清算银行",
    "麦肯锡",
    "波士顿咨询",
    "兰德公司",
    "布鲁金斯学会",
    "木头姐ARK",
}
CHART_CONTEXT_RE = re.compile(
    r"(?:\b(?:exhibit|figure|fig\.|chart|table|source|survey|respondents?|percentage|percent|"
    r"growth|inflation|gdp|forecast|index|rate|share|basis points?|bps?)\b|"
    r"图表|图\s*\d+|表\s*\d+|来源[:：]|受访者|占比|同比|环比|预测|指数|增速|利率|通胀|增长)",
    re.I,
)
NON_CHART_CONTEXT_RE = re.compile(
    r"(?:\b(?:headshot|portrait|profile|author|authors?|partner|senior partner|associate partner|"
    r"managing director|biography|bio|commentary|interview|photo|photograph|image credit|"
    r"getty|shutterstock|unsplash|istock|cover)\b|"
    r"合伙人|作者|头像|照片|访谈|人物|履历|麦肯锡评论)",
    re.I,
)
NON_CHART_FILENAME_RE = re.compile(r"(?:avatar|author|headshot|portrait|profile|logo|cover|hero|banner|photo)", re.I)
ARTICLE_STYLE_MAX_IMAGE_TOKENS = 3


def log(message: str) -> None:
    print(message, flush=True)


def normalize_space(text: str) -> str:
    return re.sub(r"\s+", " ", sanitize_text(text or "")).strip()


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
        value = value.replace("_", " ")
        value = re.sub(r"\s*-{2,}\s*", "，", value)
        value = re.sub(r"\s*-\s*", " ", value)
        return normalize_space(value)

    for sep in ("：", ":"):
        if sep in cleaned:
            head, tail = cleaned.split(sep, 1)
            return f"{head.strip()}：{readable_slug_tail(tail.strip())}".strip("： ")
    return readable_slug_tail(cleaned).strip(" -_")


def remove_redundant_title_aliases(title: str) -> str:
    cleaned = clean_leading_report_slug(canonicalize_institution_title_name(title))
    for cn_name, aliases in INSTITUTION_TITLE_ALIASES:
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
    cleaned = re.sub(r"\s*[：:]\s*", "：", cleaned)
    cleaned = re.sub(r"：{2,}", "：", cleaned)
    return limit_title_colons(cleaned).strip("：: -—")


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


def clean_display_title(title: str, institution_name: str = "") -> str:
    cleaned = remove_redundant_title_aliases(title)
    cleaned = re.sub(r"^(?:标题|微信标题)\s*[：:]\s*", "", cleaned)
    if institution_name:
        cleaned = strip_unexpected_leading_institution_prefix(cleaned, institution_name)
        cleaned = ensure_title_has_institution(
            cleaned,
            canonicalize_institution_title_name(institution_name),
        )
    return remove_redundant_title_aliases(cleaned)[:140]


def replace_first_heading(markdown: str, title: str) -> str:
    lines = markdown.splitlines()
    for idx, raw in enumerate(lines):
        if raw.strip().startswith("#"):
            lines[idx] = f"# {title}"
            return "\n".join(lines).strip() + "\n"
    return f"# {title}\n\n{markdown.strip()}\n"


def slug(value: str, max_len: int = 96) -> str:
    base = Path(value).stem if "." in value else value
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", base).strip("-._")
    return (base or "report")[:max_len]


def latest_date_dir(root: Path) -> Path:
    if not root.exists():
        raise RuntimeError(f"Dropbox output root not found: {root}")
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
    report_dirs: list[Path] = []
    for shard in sorted(date_dir.glob("shard_*"), key=lambda p: p.name):
        if not shard.is_dir():
            continue
        for item in sorted(shard.iterdir(), key=lambda p: p.name):
            if item.is_dir() and has_extraction_source(item):
                resolve_extraction_source(item)
                report_dirs.append(item)
    for item in sorted(date_dir.iterdir(), key=lambda p: p.name):
        if item.is_dir() and has_extraction_source(item):
            resolve_extraction_source(item)
            report_dirs.append(item)

    seen: set[str] = set()
    unique: list[Path] = []
    for path in report_dirs:
        key = str(path.resolve())
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def report_title(report_dir: Path, original_titles: dict | None = None) -> str:
    status_path = report_dir / "status.json"
    if status_path.exists():
        try:
            status = json.loads(status_path.read_text(encoding="utf-8", errors="ignore"))
            original_title = (original_titles or {}).get(original_report_identity(status))
            if original_title:
                return original_title
            source_pdf = status.get("source_pdf") or ""
            if source_pdf:
                return Path(source_pdf).stem[:140]
        except Exception:
            pass
    return report_dir.name[:140]


def resolve_image_path(markdown_path: Path, image_ref: str) -> Path | None:
    ref = image_ref.strip().strip("<>")
    if ref.startswith("http://") or ref.startswith("https://"):
        return None
    ref = ref.split("#", 1)[0].split("?", 1)[0]
    report_dir = markdown_path.parent.resolve()

    def within_report(candidate: Path) -> Path | None:
        resolved = candidate.resolve()
        if resolved.is_relative_to(report_dir) and resolved.is_file():
            return resolved
        return None

    # Original filenames are intentionally not copied into private handoffs.
    # Resolve the producer's exact source-bound aliases to retained assets.
    map_path = report_dir / "source_image_map.json"
    if map_path.is_file() and not map_path.is_symlink():
        try:
            mapping = json.loads(map_path.read_text(encoding="utf-8"))
            if (isinstance(mapping, dict) and mapping.get("version") == 1
                    and mapping.get("source_sha256") == hashlib.sha256(markdown_path.read_bytes()).hexdigest()
                    and isinstance(mapping.get("images"), dict)):
                target = mapping["images"].get(Path(ref).as_posix())
                if isinstance(target, str) and not Path(target).is_absolute() and ".." not in Path(target).parts:
                    resolved = within_report(report_dir / target)
                    if resolved:
                        return resolved
        except (OSError, ValueError, TypeError):
            pass
    for candidate in [
        markdown_path.parent / ref,
        markdown_path.parent / "mineru_raw" / ref,
        markdown_path.parent.parent / ref,
    ]:
        resolved = within_report(candidate)
        if resolved:
            return resolved
    basename = Path(ref).name
    for candidate in markdown_path.parent.rglob(basename):
        resolved = within_report(candidate)
        if resolved:
            return resolved
    return None


def find_disclosure_start(lines: list[str]) -> int:
    if not lines:
        return 0
    minimum_index = max(12, len(lines) // 3)
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if idx < minimum_index:
            continue
        normalized = re.sub(r"^#+\s*", "", line)
        normalized = re.sub(r"^(?:[IVXLCDM]+|\d+)[.)]?\s+", "", normalized, flags=re.I)
        if DISCLOSURE_RE.search(normalized) or DISCLOSURE_BODY_RE.search(line):
            return idx
    return len(lines)


def strip_details_blocks(lines: list[str]) -> list[str]:
    cleaned: list[str] = []
    in_details = False
    for raw in lines:
        line = raw.strip().lower()
        if line.startswith("<details"):
            in_details = True
            continue
        if in_details:
            if "</details>" in line:
                in_details = False
            continue
        cleaned.append(raw)
    return cleaned


def is_noise_line(line: str) -> bool:
    text = line.strip()
    if not text:
        return False
    if EMAIL_RE.search(text) or PHONE_RE.search(text):
        return True
    if COPYRIGHT_RE.search(text):
        return True
    if NOISE_LINE_RE.search(text):
        return True
    if TABLE_LINE_RE.match(text) or TABLE_SEP_RE.match(text):
        return True
    if "<lcel>" in text or "<nl>" in text:
        return True
    # Drop obvious name/title-only author lines in the front matter.
    if len(text) < 45 and re.search(r"\b(?:Ph\.?D\.?|CFA|CPA|Analyst|Strategist)\b", text, re.I):
        return True
    if len(text) < 45 and AUTHOR_NAME_RE.match(text) and not re.search(r"\b(?:PMI|Source|Figure|Exhibit|Industry|Index)\b", text):
        return True
    return False


def is_public_or_consulting_report(report_dir: Path, title: str = "", source_preview: str = "") -> bool:
    institution = infer_institution_name(report_dir.name, title, source_preview)
    if institution in PUBLIC_AND_CONSULTING_INSTITUTIONS:
        return True
    path_hint = str(report_dir).lower()
    return "/institutions/" in path_hint or "/consulting/" in path_hint or "/ark/" in path_hint


def chart_context(lines: list[str], index: int, radius: int = 5) -> str:
    start = max(0, index - radius)
    end = min(len(lines), index + radius + 1)
    return "\n".join(line.strip() for line in lines[start:end] if line.strip())


def image_edge_density(image: Any) -> float:
    try:
        gray = image.convert("L").resize((96, 96))
        pixels = list(gray.getdata())
    except Exception:
        return 0.0
    edges = 0
    total = 0
    width = 96
    for y in range(95):
        row = y * width
        next_row = (y + 1) * width
        for x in range(95):
            current = pixels[row + x]
            if abs(current - pixels[row + x + 1]) > 26 or abs(current - pixels[next_row + x]) > 26:
                edges += 1
            total += 1
    return edges / max(1, total)


def chart_image_score(path: Path, context: str = "") -> tuple[int, str]:
    score = 0
    reasons: list[str] = []
    if NON_CHART_FILENAME_RE.search(path.name):
        score -= 4
        reasons.append("non_chart_filename")
    if NON_CHART_CONTEXT_RE.search(context):
        score -= 5
        reasons.append("non_chart_context")
    if CHART_CONTEXT_RE.search(context):
        score += 6
        reasons.append("chart_context")

    try:
        from PIL import Image, ImageStat

        with Image.open(path) as image:
            width, height = image.size
            area = width * height
            ratio = width / max(1, height)
            if width < 320 or height < 180 or area < 100_000:
                return -100, f"too_small:{width}x{height}"
            if ratio < 0.38 or ratio > 4.8:
                score -= 3
                reasons.append(f"odd_ratio:{ratio:.2f}")
            if 1.05 <= ratio <= 3.8:
                score += 1
                reasons.append("chart_ratio")
            if 0.72 <= ratio <= 1.35 and not CHART_CONTEXT_RE.search(context):
                score -= 3
                reasons.append("square_without_context")
            density = image_edge_density(image)
            if density >= 0.10:
                score += 2
                reasons.append(f"edge:{density:.2f}")
            elif density < 0.045:
                score -= 2
                reasons.append(f"low_edge:{density:.2f}")
            stat = ImageStat.Stat(image.convert("L").resize((80, 80)))
            if stat.stddev and stat.stddev[0] > 34:
                score += 1
                reasons.append("contrast")
            if area >= 350_000:
                score += 1
                reasons.append("large")
    except Exception as exc:
        reasons.append(f"image_probe_failed:{str(exc)[:80]}")

    return score, ",".join(reasons)


def should_keep_report_image(path: Path, context: str, strict_chart: bool) -> tuple[bool, str]:
    if not strict_chart:
        return True, "legacy"
    if not CHART_CONTEXT_RE.search(context) and not re.search(r"(?:chart|figure|fig|exhibit|table|graph|plot)", path.name, re.I):
        return False, "missing_chart_context"
    score, reason = chart_image_score(path, context)
    return score >= 3, f"score={score};{reason}"


def first_body_line(lines: list[str]) -> int:
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line or line.startswith("#") or IMAGE_RE.search(line) or is_noise_line(line):
            continue
        if len(normalize_space(line)) >= 80:
            return idx
    return 0


def collect_initial_headings(lines: list[str], body_start: int) -> list[str]:
    headings: list[str] = []
    for raw in lines[:body_start]:
        line = raw.strip()
        if not line.startswith("#"):
            continue
        if DISCLOSURE_RE.search(line):
            continue
        if len(headings) >= 3:
            break
        headings.append(line)
    return headings


def copy_resolved_image_for_report(
    src: Path,
    assets_dir: Path,
    image_index: int,
    score_reason: str = "",
) -> tuple[str, dict[str, Any]] | None:
    suffix = src.suffix.lower()
    if suffix not in {".png", ".jpg", ".jpeg", ".webp"}:
        return None
    assets_dir.mkdir(parents=True, exist_ok=True)
    if suffix == ".webp":
        target = assets_dir / f"fig_{image_index:03d}.png"
        try:
            from PIL import Image

            Image.open(src).convert("RGB").save(target)
        except Exception:
            target = assets_dir / f"fig_{image_index:03d}.webp"
            shutil.copy2(src, target)
    else:
        target = assets_dir / f"fig_{image_index:03d}{suffix}"
        shutil.copy2(src, target)
    token = f"[[PORTAL_IMAGE_{image_index:03d}]]"
    meta = {"token": token, "source_path": str(src), "path": str(target), "relative_path": str(target.name)}
    if score_reason:
        meta["chart_filter"] = score_reason
    return token, meta


def copy_image_for_report(
    source_markdown: Path,
    image_ref: str,
    assets_dir: Path,
    image_index: int,
) -> tuple[str, dict[str, Any]] | None:
    src = resolve_image_path(source_markdown, image_ref)
    if not src:
        return None
    return copy_resolved_image_for_report(src, assets_dir, image_index)


def prepare_clean_markdown(
    report_dir: Path,
    out_dir: Path,
    max_images: int,
    strict_chart_images: bool = False,
    preserve_source: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    source_markdown = resolve_extraction_source(report_dir).path
    lines = source_markdown.read_text(encoding="utf-8", errors="ignore").splitlines()
    if preserve_source:
        body_start, headings = 0, []
    else:
        lines = strip_details_blocks(lines[: find_disclosure_start(lines)])
        body_start = first_body_line(lines)
        headings = collect_initial_headings(lines, body_start)

    output_lines: list[str] = []
    if headings:
        output_lines.extend(headings)
        output_lines.append("")
    elif not preserve_source or not any(line.startswith("# ") for line in lines):
        output_lines.extend([f"# {report_title(report_dir)}", ""])

    assets_dir = out_dir / "assets"
    figures: list[dict[str, Any]] = []
    image_index = 1
    previous_blank = False
    from wechat_image_quality import source_chart_images
    retained_source_images = source_chart_images(report_dir, require_verified=strict_chart_images)
    source_bound_inventory = any((report_dir / name).exists() for name in
                                 ('source_figure_map.json', 'source_original_figures.json'))

    for source_index, raw in enumerate(lines[body_start:], start=body_start):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            if not previous_blank:
                output_lines.append("")
                previous_blank = True
            continue
        previous_blank = False

        image_match = IMAGE_RE.search(stripped)
        if image_match:
            if preserve_source:
                # Keep captions and surrounding sentences when a figure shares a line with text.
                caption = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", stripped).strip()
                if caption:
                    output_lines.append(caption)
            if source_bound_inventory:
                # The audited inventory below decides which original exhibits
                # survive; raw Markdown order must not reintroduce portraits.
                continue
            if max_images <= 0 or image_index <= max_images:
                src = resolve_image_path(source_markdown, image_match.group(1))
                copied = None
                if src:
                    keep_image, score_reason = should_keep_report_image(
                        src,
                        chart_context(lines, source_index),
                        strict_chart_images,
                    )
                    if keep_image:
                        copied = copy_resolved_image_for_report(src, assets_dir, image_index, score_reason)
                    else:
                        log(f"  Skip non-chart image {src.name}: {score_reason}")
                if copied:
                    token, meta = copied
                    figures.append(meta)
                    output_lines.extend(["", token, ""])
                    image_index += 1
            continue

        if not preserve_source and (is_noise_line(stripped) or (stripped.startswith("<") and stripped.endswith(">"))):
            continue
        output_lines.append(stripped)

    # OCR page text intentionally contains no fabricated image references.
    # Carry its independently authenticated original exhibits into translation
    # even when the text model/source Markdown did not mention an image token.
    copied_sources = {str(Path(row['source_path']).resolve()) for row in figures}
    for path in retained_source_images:
        if max_images > 0 and image_index > max_images:
            break
        if str(path.resolve()) in copied_sources:
            continue
        copied = copy_resolved_image_for_report(path, assets_dir, image_index, 'source_bound_original')
        if copied:
            token, meta = copied
            meta['source_kind'] = ('ocr_original' if (report_dir / 'source_original_figures.json').is_file() else 'mineru')
            figures.append(meta)
            output_lines.extend(['', token, ''])
            copied_sources.add(str(path.resolve()))
            image_index += 1
    clean_md = "\n".join(output_lines)
    clean_md = re.sub(r"\n{4,}", "\n\n\n", clean_md).strip() + "\n"
    return (clean_md if preserve_source else sanitize_text(clean_md)), figures


def split_markdown_chunks(markdown: str, max_chars: int) -> list[str]:
    paragraphs = re.split(r"(\n\s*\n)", markdown)
    chunks: list[str] = []
    current = ""
    for part in paragraphs:
        if not part and not current:
            continue
        if current and len(current) + len(part) > max_chars:
            chunks.append(current.strip())
            current = part
        else:
            current += part
    if current.strip():
        chunks.append(current.strip())
    final_chunks: list[str] = []
    for chunk in chunks:
        if len(chunk) <= max_chars * 1.3:
            final_chunks.append(chunk)
            continue
        for start in range(0, len(chunk), max_chars):
            final_chunks.append(chunk[start : start + max_chars])
    return final_chunks


def parse_json_response(response: requests.Response, label: str) -> dict[str, Any]:
    try:
        data = response.json()
    except Exception as exc:
        raise RuntimeError(f"{label}: HTTP {response.status_code}, non-json response: {response.text[:500]}") from exc
    if response.status_code >= 400:
        raise RuntimeError(f"{label}: HTTP {response.status_code}, response={json.dumps(data, ensure_ascii=False)[:1000]}")
    return data


def call_deepseek(
    prompt: str,
    args: argparse.Namespace,
    label: str,
    temperature: float = 0.15,
    system_content: str | None = None,
    max_attempts: int | None = None,
) -> str:
    if getattr(args, "offline_only", False):
        raise RuntimeError("Paid editorial calls are disabled for offline-only PDF replay")
    api_keys = deepseek_api_keys_from_env()
    if not api_keys:
        raise RuntimeError("Missing DEEPSEEK_API_KEY")

    payload: dict[str, Any] = {
        "model": args.model,
        "temperature": temperature,
        "messages": [
            {
                "role": "system",
                "content": system_content or (
                    "你是专业金融研报中文精译编辑。忠实翻译，不编造，不输出解释。"
                    "保留 Markdown 结构和图片占位符。"
                ),
            },
            {"role": "user", "content": prompt},
        ],
    }
    response = request_with_key_fallback(
        args.deepseek_base_url.rstrip("/") + "/chat/completions",
        headers={"Content-Type": "application/json"},
        payload=payload,
        label=label,
        api_keys=api_keys,
        timeout=args.deepseek_timeout,
        max_attempts=max_attempts if max_attempts is not None else max(1, int(args.deepseek_retries)),
        retry_base_seconds=5,
        retry_max_seconds=60,
        logger=log,
    )
    data = parse_json_response(response, label)
    return data["choices"][0]["message"]["content"].strip()


def title_is_sensitive(title: str, args: argparse.Namespace) -> bool:
    """Compatibility helper: detect titles that need deterministic cooling.

    The report is no longer skipped. The caller rewrites its public title while
    retaining the report and article body.
    """
    del args
    return bool(wechat_title_neutrality_issues(title))


def offline_translator(args: argparse.Namespace, cache_dir: Path | None = None):
    from offline_translation import OfflineTranslator

    if cache_dir is not None:
        args._offline_translator = OfflineTranslator(cache_dir=cache_dir)
    elif not hasattr(args, "_offline_translator"):
        args._offline_translator = OfflineTranslator()
    return args._offline_translator


def offline_translation_provider() -> str:
    from offline_translation import PROVIDER
    return PROVIDER


def record_translation_source_fallback(args: argparse.Namespace, phase: str, event: dict[str, Any]) -> None:
    fallbacks = getattr(args, '_translation_source_fallbacks', None)
    if fallbacks is None:
        args._translation_source_fallbacks = fallbacks = []
    fallbacks.append({'phase': phase, **event})
    diagnostic_path = getattr(args, '_translation_diagnostics_path', None)
    if diagnostic_path is not None:
        from offline_translation import atomic_json
        atomic_json(Path(diagnostic_path), {'untranslated_unit_count': len(fallbacks), 'fallbacks': fallbacks})
    log('  部分内容保留原文' + (f"（第 {event['line']} 行）" if phase == 'body' else '（标题）'))


def translate_chunk(chunk: str, args: argparse.Namespace, chunk_index: int, chunk_total: int) -> str:
    # Compatibility entry point: model inference is local, with no API fallback.
    del chunk_index, chunk_total
    return offline_translator(args).translate_markdown(chunk, target="zh", source=None,
        source_fallback=lambda event: record_translation_source_fallback(args, 'body', event))


def translate_markdown(markdown: str, args: argparse.Namespace, *, preserve_source=False) -> str:
    # The adapter preserves Markdown/image tokens and checkpoints individual
    # text segments. A resumed report reuses its successful segment translations.
    text = offline_translator(args).translate_markdown(markdown, target="zh", source=None,
        source_fallback=lambda event: record_translation_source_fallback(args, 'body', event))
    if markdown.strip() and not text.strip():
        raise RuntimeError("Local report translation returned an empty result")
    return (text if preserve_source else sanitize_text(text)).strip() + "\n"


def remove_unwanted_image_tokens(markdown: str, allowed_tokens: list[str]) -> str:
    allowed = set(allowed_tokens)

    def replace(match: re.Match[str]) -> str:
        token = f"[[PORTAL_IMAGE_{match.group(1)}]]"
        return token if token in allowed else ""

    text = IMAGE_TOKEN_RE.sub(replace, markdown)
    text = re.sub(r"\n{4,}", "\n\n\n", text)
    return text.strip()


def insert_article_tokens(markdown: str, tokens: list[str]) -> str:
    if not tokens:
        return markdown.strip() + "\n"
    text = remove_unwanted_image_tokens(markdown, tokens)
    present = [token for token in tokens if token in text]
    missing = [token for token in tokens if token not in present]
    if not missing:
        return text.strip() + "\n"

    lines = text.splitlines()
    h2_indices = [idx for idx, line in enumerate(lines) if line.startswith("## ")]
    # Put one image at each section boundary. With the required three H2s this
    # keeps all three charts inside the narrative instead of appending one at
    # the end when DeepSeek forgets the placeholders.
    insert_positions = h2_indices or [min(len(lines), 4)]
    offset = 0
    for token, pos in zip(missing, insert_positions):
        insert_at = min(len(lines), pos + offset)
        lines.insert(insert_at, "")
        lines.insert(insert_at + 1, token)
        lines.insert(insert_at + 2, "")
        offset += 3
    if len(missing) > len(insert_positions):
        for token in missing[len(insert_positions) :]:
            lines.extend(["", token, ""])
    return re.sub(r"\n{4,}", "\n\n\n", "\n".join(lines)).strip() + "\n"


def build_article_style_prompt(markdown: str, title: str, institution_name: str, image_tokens: list[str]) -> str:
    token_text = ", ".join(image_tokens) if image_tokens else "无可用图表占位符"
    source = markdown[: min(len(markdown), 22_000)]
    prompt = f"""
你是 KC桌面“外资精译”栏目的微信公众号研究导读主笔。请把下面的公共机构/咨询公司英文报告，改写成和国际机构报告系列一致的中文微信文章。

写作目标：
- 不是逐段翻译，而是基于原报告写一篇完整、顺滑、有主线的中文综述。
- 保留报告里的核心数据、结论和因果链，只写最能支撑主判断的证据。
- 删除作者介绍、头像说明、访谈口吻、网页导航、版权页、脚注长串、目录、免责声明、机构自我宣传。
- 不能编造原文没有的信息；如果某个数字不确定，就不要写。
- 语言要像人工编辑润色过：句长有变化，不要整齐排比，不要用模板化转折堆段落。

格式要求：
1. 第一行必须是 `# {{机构中文名}}：{{短标题}}`，标题短、清楚、事实化；优先 20-35 个中文字符，最多一个冒号。
   - 原报告标题是最高权重的命题底稿，必须保留其中定义主题的公司、产品、技术、地区和关键词；允许用原文明确支持的增长、下降、压力、盈利、创纪录、超预期、改善、回升、指引变化、数据对比或反常识事实增强点击意愿。
   - 不要写英文机构简称或 ticker，例如 GS、JPM、JEF、NOM、BARC、MS、DB、Citi；不要写“核心观点”“关键要点”“研报速览”。
   - 冒号后不要重复机构或来源类型，禁止“联合国贸发会议：联合国贸发报告，……”“麦肯锡：麦肯锡报告称，……”这类写法；冒号后直接写研究对象或事实主题。
   - 标题禁止危机、骗局、崩盘、恐慌、失败、赢家、输家、高估、低估、抄底、稳赚、必涨、震惊、唯一真相及“不是……而是……”等煽动、对立或行动建议；不要删除正常研究事实。涉及中国相关主题时仍保留具体公司、城市、数据、时间和研究对象，只中性化确有必要的立场词。
   - 军事、国防、战争、选举、政党、制裁和地缘政治等标签不进入标题；只写可公开表达的行业、技术、运营、数据或区域研究主题，但仍须生成文章。
   - 原始标题不适合直接公开时，只改写标题；绝不能拒绝、略过或删除报告，正文仍须完整生成。
   - 标题不要把三段以上信息塞满；只保留一个事实主题，其余放在开头自然展开。禁止“研究主题与行业变化观察”“某公司业务与近期数据观察”“某行业数据与主题变化观察”等占位标题。
2. 正文控制在 900-1200 个中文字符，写成短导读，不要展开成完整长文。
3. 开头 1-2 段要自然带出 4-6 个长尾关键词，例如国家/行业/政策/数据/公司/技术词，让读者从搜一搜进入也能立刻判断相关性。
4. 使用 3 个 `##` 小节，每个小节标题都要是完整、中性的事实句，读标题就知道本节对象和信息，不使用好坏评价或冲突式措辞。
5. 每个小节只保留 1 段，段落要像专业报告导读，避免散乱摘抄。每段必须以完整句结束，不能停在逗号、分号、冒号、连接词或半句话上；输出前修正“。，”“，。”等标点。
6. 插入 1-2 条 `> **KC评论：** ...`，紧跟它所解释的正文或图表。每条写 2-3 个完整句：先锚定原文事实，再拆一层因果，最后指出一个更值得观察的变量；不要空泛，也不要夹带 CTA。
7. 如有可用图表占位符，只能从这些 token 里选 1-3 个并原样插入，单独成行：{token_text}
8. 不要输出任何 CTA、广告、扫码、社群、知识星球、每日汇编、喂给 AI、网站、域名、关注或星标表达；系统会在最结尾统一插入固定信息。
9. 标题、正文和 KC评论不要直接输出“经济、投资、财经、金融、股票、股价、股市、理财、证券、券商、收益率、资产定价”等直白词；改成“宏观环境、研究、观察、资金、公司、报价、市场、回报表现、市场定价”等中性表达。
10. 涉及中国、国内、内地、大陆、人民币、A股、港股时，必须使用中性客观表达；不要写“不好、不行、疲弱、低迷、恶化、危机、衰退、崩盘、放缓、压力、拖累、唱衰”等负面判断。
11. 如果是单一公司报告，只写公司情况、行业变化、业务进展、竞争格局和报告事实；禁止输出目标价、评级、买入、卖出、增持、减持、推荐、荐股、Buy、Sell、Overweight、Underweight、Outperform、Underperform、PT、TP、PO 等卖方操作口径。
12. 不要输出代码块，不要输出英文原文，不要输出“以下是”等解释。

机构中文名：{institution_name or "该机构"}
原报告标题：{title}

已清洗原文：
{source}
""".strip()
    return compose_wechat_editor_prompt(prompt)


def generate_article_style_markdown(
    clean_markdown: str,
    title: str,
    institution_name: str,
    figures: list[dict[str, Any]],
    args: argparse.Namespace,
) -> str:
    image_tokens = [str(item.get("token") or "") for item in figures[:ARTICLE_STYLE_MAX_IMAGE_TOKENS] if item.get("token")]
    prompt = build_article_style_prompt(clean_markdown, title, institution_name, image_tokens)
    cache_path = None
    cache_root = getattr(args, "_generation_cache_dir", None)
    if cache_root is not None:
        identity = json.dumps({"prompt": prompt, "system": WECHAT_EDITOR_SYSTEM_PROMPT,
            "model": getattr(args, "model", "deepseek-flash"), "version": "wechat-editorial-v1"}, sort_keys=True)
        cache_path = Path(cache_root) / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
        if cache_path.is_file():
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            body = saved.get("article", "")
            if body and not set(audit_wechat_article_markdown(body)) & WECHAT_ARTICLE_BLOCKERS:
                log("  Reused source-matched editorial checkpoint")
                return body
    article = call_deepseek(
        prompt,
        args,
        f"article-style rewrite: {title[:40]}",
        temperature=0.38,
        system_content=WECHAT_EDITOR_SYSTEM_PROMPT,
    )
    article = article.replace("```markdown", "").replace("```", "")
    article = insert_article_tokens(article, image_tokens)
    article, _stock_changes = sanitize_wechat_stock_language(article)
    article, quality_changes = sanitize_wechat_article_markdown(article)
    if quality_changes:
        log(f"  Editorial guard removed {len(quality_changes)} generated block(s): {title[:60]}")
    article = insert_article_tokens(article, image_tokens)
    blocking_issues = [
        issue
        for issue in audit_wechat_article_markdown(article)
        if issue in WECHAT_ARTICLE_BLOCKERS
    ]
    if blocking_issues:
        raise RuntimeError(f"WeChat article failed deterministic editorial guard: {blocking_issues}")
    article = sanitize_text(article).strip() + "\n"
    if cache_path is not None and not jefferies_wechat_match(article):
        from offline_translation import atomic_json
        atomic_json(cache_path, {"article": article, "provider": "deepseek-editorial"})
    return article


def wechat_title_from_filename(
    source_filename: str, translated_md: str, institution_name: str,
    args: argparse.Namespace, *, editorial: bool = True,
) -> tuple[str, dict[str, Any]]:
    cache_root = getattr(args, "_generation_cache_dir", None)
    if not editorial or cache_root is None:
        return _generate_wechat_title_from_filename(source_filename, translated_md, institution_name, args, editorial=editorial)
    contract = hashlib.sha256(Path(__file__).with_name("wechat_title_optimizer.py").read_bytes()).hexdigest()
    identity = json.dumps({"source": source_filename, "body": translated_md, "institution": institution_name,
        "model": getattr(args, "model", "deepseek-flash"), "refine": getattr(args, "title_refine", True),
        "contract": contract, "version": "filename-title-v1"}, ensure_ascii=False, sort_keys=True)
    path = Path(cache_root) / "titles" / (hashlib.sha256(identity.encode()).hexdigest() + ".json")
    if path.is_file():
        row = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(row.get("title"), str) and row["title"] and isinstance(row.get("decision"), dict):
            log("  Reused source-matched filename title checkpoint")
            return row["title"], row["decision"]
    title, decision = _generate_wechat_title_from_filename(source_filename, translated_md, institution_name, args, editorial=True)
    # A failed/rejected provider response must remain eligible for correction.
    if title and not decision.get("needs_model_repair"):
        from offline_translation import atomic_json
        atomic_json(path, {"title": title, "decision": decision})
    return title, decision


def _generate_wechat_title_from_filename(
    source_filename: str,
    translated_md: str,
    institution_name: str,
    args: argparse.Namespace,
    *,
    editorial: bool = True,
) -> tuple[str, dict[str, Any]]:
    if not editorial:
        from offline_translation import OfflineTranslationValidationError
        try:
            translated = offline_translator(args).translate(source_filename, target="zh")
        except OfflineTranslationValidationError as error:
            record_translation_source_fallback(args, 'title', {
                'source_sha256': hashlib.sha256(source_filename.encode()).hexdigest(), 'reason': str(error),
            })
            return source_filename, {
                'selected_title': source_filename, 'selection_reason': 'offline_source_retained',
                'source_retained': True, 'needs_model_repair': True,
                'translation_provider': offline_translation_provider(), 'repair_attempted': False,
            }
        selected, decision = decide_filename_anchored_title(
            [translated], source_filename, institution_name, evidence_text=translated_md,
        )
        decision.update(translation_provider=offline_translation_provider(), repair_attempted=False)
        return selected, decision
    if not getattr(args, "title_refine", True):
        return decide_filename_anchored_title([], source_filename, institution_name)
    article_excerpt = re.sub(r"[ \t]+", " ", re.sub(r"[#>*`!\\[\\]()]+", " ", translated_md))
    article_excerpt = re.sub(r"\n{2,}", "\n", article_excerpt).strip()[:2200]
    prompt = build_filename_title_translation_prompt(source_filename, institution_name, article_excerpt)
    try:
        raw = call_deepseek(
            prompt,
            args,
            f"WeChat filename title: {source_filename[:40]}",
            temperature=0.25,
            system_content="你是中文标题编辑，以原始 PDF 文件名为语义锚点，公开标题必须事实化、无立场、无好坏判断，只输出严格 JSON。",
        )
        candidates = extract_title_candidates(raw)
    except Exception as exc:
        log(f"  Filename-anchored title fine-tuning failed, using deterministic filename fallback: {exc}")
        candidates = []
    selected, decision = decide_filename_anchored_title(
        candidates,
        source_filename,
        institution_name,
        evidence_text=article_excerpt,
    )
    decision["repair_attempted"] = False
    if not decision.get("needs_model_repair"):
        return selected, decision

    repair_reasons = list(decision.get("selected_quality_issues") or [])
    for rejected in decision.get("rejected_candidates", [])[:6]:
        repair_reasons.extend(rejected.get("reasons") or [])
    repair_prompt = build_filename_title_repair_prompt(
        source_filename,
        institution_name,
        article_excerpt,
        candidates,
        list(dict.fromkeys(repair_reasons)),
    )
    try:
        repair_raw = call_deepseek(
            repair_prompt,
            args,
            f"WeChat title repair: {source_filename[:40]}",
            temperature=0.15,
            system_content="你是中文标题纠错编辑，只输出严格 JSON；标题必须完整、自然、事实化、无立场、无好坏判断。",
        )
        repair_candidates = extract_title_candidates(repair_raw)
        repaired, repaired_decision = decide_filename_anchored_title(
            [*repair_candidates, *candidates],
            source_filename,
            institution_name,
            evidence_text=article_excerpt,
        )
        repaired_decision["repair_attempted"] = True
        repaired_decision["initial_selection"] = {
            "title": selected,
            "reason": decision.get("selection_reason"),
            "quality_issues": decision.get("selected_quality_issues", []),
        }
        repaired_decision["repair_candidates"] = repair_candidates
        return repaired, repaired_decision
    except Exception as exc:
        decision["repair_attempted"] = True
        decision["repair_error"] = str(exc)
        log(f"  Filename title repair failed, keeping deterministic fallback: {exc}")
        return selected, decision


def register_cjk_font() -> str:
    try:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        return "STSong-Light"
    except Exception as exc:
        log(f"Could not register STSong-Light CID font: {exc}")
    candidates = [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for path in candidates:
        if not Path(path).exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont("PORTAL_CJK", path))
            return "PORTAL_CJK"
        except Exception as exc:
            log(f"Skip font {path}: {exc}")
    return "Helvetica"


def xml_text(text: str) -> str:
    escaped = html.escape(normalize_space(text), quote=False)
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", escaped)
    return escaped


def require_reportlab() -> None:
    if SimpleDocTemplate is None:
        raise RuntimeError("Missing reportlab dependency. Please pip install reportlab.")


def image_flowable(path: Path, max_width: float, max_height: float) -> Any | None:
    if not path.exists():
        return None
    try:
        img = RLImage(str(path))
        ratio = min(max_width / img.imageWidth, max_height / img.imageHeight, 1.0)
        img.drawWidth = img.imageWidth * ratio
        img.drawHeight = img.imageHeight * ratio
        img.hAlign = "CENTER"
        return img
    except Exception as exc:
        log(f"Skip image {path}: {exc}")
        return None


def normalize_image_token_lines(markdown: str) -> str:
    return IMAGE_TOKEN_RE.sub(lambda m: f"\n[[PORTAL_IMAGE_{m.group(1)}]]\n", markdown)


def first_heading(markdown: str, fallback: str) -> str:
    for raw in markdown.splitlines():
        line = raw.strip()
        if line.startswith("#"):
            title = re.sub(r"^#+\s*", "", line).strip()
            if title:
                return title[:140]
    return fallback[:140]


def build_styles(font: str) -> dict[str, ParagraphStyle]:
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="PortalBrand", fontName=font, fontSize=18, leading=23, alignment=TA_CENTER, textColor=colors.HexColor("#0B3B75"), spaceAfter=10))
    styles.add(ParagraphStyle(name="PortalTitle", fontName=font, fontSize=20, leading=27, alignment=TA_CENTER, spaceAfter=14))
    styles.add(ParagraphStyle(name="PortalH1", fontName=font, fontSize=15, leading=21, spaceBefore=14, spaceAfter=7, textColor=colors.HexColor("#0B3B75")))
    styles.add(ParagraphStyle(name="PortalH2", fontName=font, fontSize=13, leading=19, spaceBefore=11, spaceAfter=6, textColor=colors.HexColor("#1E5A8A")))
    styles.add(ParagraphStyle(name="PortalBody", fontName=font, fontSize=10.2, leading=16, spaceAfter=6))
    styles.add(ParagraphStyle(name="PortalBullet", fontName=font, fontSize=10.2, leading=16, leftIndent=0.45 * cm, firstLineIndent=-0.25 * cm, spaceAfter=5))
    styles.add(ParagraphStyle(name="PortalCaption", fontName=font, fontSize=8.2, leading=11, alignment=TA_CENTER, textColor=colors.HexColor("#666666"), spaceAfter=8))
    styles.add(ParagraphStyle(name="PortalFootnote", fontName=font, fontSize=8, leading=11, textColor=colors.HexColor("#777777"), alignment=TA_CENTER))
    return styles


def draw_page_brand(font: str):
    def wrap_footer_lines(text: str, canvas, max_width: float) -> list[str]:
        words = text.split()
        lines: list[str] = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if current and canvas.stringWidth(candidate, font, 6.2) > max_width:
                lines.append(current)
                current = word
            else:
                current = candidate
        if current:
            lines.append(current)
        return lines[:3]

    def _draw(canvas, doc) -> None:
        width, height = A4
        canvas.saveState()
        canvas.setFillColor(colors.HexColor(PDF_WATERMARK_COLOR))
        canvas.setFont(font, 9)
        canvas.drawString(1.45 * cm, height - 0.43 * cm, BRAND)
        canvas.drawCentredString(width / 2, height - 0.43 * cm, PDF_WATERMARK)
        canvas.drawCentredString(width / 2, 0.86 * cm, PDF_WATERMARK)
        canvas.setFillColor(colors.HexColor("#8A8A8A"))
        canvas.setFont(font, 6.2)
        footer_lines = wrap_footer_lines(PDF_FOOTER_DISCLAIMER, canvas, width - 3.0 * cm)
        for idx, line in enumerate(reversed(footer_lines)):
            canvas.drawCentredString(width / 2, (0.34 + idx * 0.20) * cm, line)
        canvas.setFillColor(colors.HexColor(PDF_WATERMARK_COLOR))
        canvas.drawRightString(width - 1.45 * cm, 0.86 * cm, str(doc.page))
        canvas.restoreState()

    return _draw


def flush_paragraph(buffer: list[str], story: list[Any], styles: dict[str, ParagraphStyle]) -> None:
    if not buffer:
        return
    text = " ".join(item.strip() for item in buffer if item.strip())
    if text:
        story.append(Paragraph(xml_text(text), styles["PortalBody"]))
    buffer.clear()


def render_pdf(translated_markdown: str, figures: list[dict[str, Any]], output_pdf: Path, title_hint: str) -> None:
    require_reportlab()
    font = register_cjk_font()
    styles = build_styles(font)
    token_to_path = {item["token"]: Path(item["path"]) for item in figures}
    title = first_heading(translated_markdown, title_hint)

    doc = SimpleDocTemplate(
        str(output_pdf),
        pagesize=A4,
        rightMargin=1.55 * cm,
        leftMargin=1.55 * cm,
        topMargin=1.25 * cm,
        bottomMargin=1.25 * cm,
        title=normalize_space(f"{BRAND} {title}"),
    )

    story: list[Any] = [
        Paragraph(BRAND, styles["PortalBrand"]),
        Paragraph(xml_text(title), styles["PortalTitle"]),
        Spacer(1, 0.2 * cm),
    ]

    paragraph_buffer: list[str] = []
    image_count = 0
    markdown = normalize_image_token_lines(translated_markdown)
    for raw in markdown.splitlines():
        line = raw.strip()
        if not line:
            flush_paragraph(paragraph_buffer, story, styles)
            continue
        token_match = IMAGE_TOKEN_RE.fullmatch(line)
        if token_match:
            flush_paragraph(paragraph_buffer, story, styles)
            token = f"[[PORTAL_IMAGE_{token_match.group(1)}]]"
            img_path = token_to_path.get(token)
            if img_path:
                flowable = image_flowable(img_path, max_width=16.2 * cm, max_height=12.0 * cm)
                if flowable:
                    image_count += 1
                    story.append(Spacer(1, 0.12 * cm))
                    story.append(flowable)
                    story.append(Paragraph(f"图表 {image_count}", styles["PortalCaption"]))
            continue
        if line.startswith("#"):
            flush_paragraph(paragraph_buffer, story, styles)
            heading = re.sub(r"^#+\s*", "", line).strip()
            if not heading:
                continue
            level = len(line) - len(line.lstrip("#"))
            if level <= 1:
                if normalize_space(heading) == normalize_space(title):
                    continue
                story.append(Paragraph(xml_text(heading), styles["PortalH1"]))
            else:
                story.append(Paragraph(xml_text(heading), styles["PortalH2"]))
            continue
        if re.match(r"^[-*]\s+", line) or re.match(r"^\d+[.)]\s+", line):
            flush_paragraph(paragraph_buffer, story, styles)
            bullet = re.sub(r"^(?:[-*]|\d+[.)])\s+", "", line).strip()
            story.append(Paragraph("- " + xml_text(bullet), styles["PortalBullet"]))
            continue
        if TABLE_SEP_RE.match(line):
            continue
        if TABLE_LINE_RE.match(line):
            flush_paragraph(paragraph_buffer, story, styles)
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            story.append(Paragraph(xml_text("  |  ".join(cells)), styles["PortalBody"]))
            continue
        paragraph_buffer.append(line)
    flush_paragraph(paragraph_buffer, story, styles)

    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    doc.build(story, onFirstPage=draw_page_brand(font), onLaterPages=draw_page_brand(font))
    if not output_pdf.exists() or output_pdf.stat().st_size < 1024:
        raise RuntimeError(f"PDF was not created or is too small: {output_pdf}")
    log(f"PDF generated: {output_pdf} ({output_pdf.stat().st_size} bytes)")


def reusable_upstream_editorial(report_dir: Path, figures: list[dict[str, Any]]) -> tuple[str, BoundArticle] | None:
    bound = read_bound_article(report_dir)
    if bound is None or re.search(r"未检测到 DEEPSEEK_API_KEY|请复制.*prompt|DeepSeek.{0,100}(?:失败|failed)", bound.article, re.I):
        return None
    if set(audit_wechat_article_markdown(bound.article)) & (WECHAT_ARTICLE_BLOCKERS | {"missing_h1"}):
        return None
    # Old article assets and the fixed WeChat footer belong to the upstream
    # rendering. Use only this renderer's freshly filtered chart references.
    from finalize_outputs import GRAY_DISCLAIMER
    body = bound.article.replace(GRAY_DISCLAIMER, "")
    body = IMAGE_RE.sub("", body)
    body = re.sub(r"<img\b[^>]*>", "", body, flags=re.I)
    body = IMAGE_TOKEN_RE.sub("", body)
    body, _changes = sanitize_wechat_article_markdown(body)
    tokens = [str(item["token"]) for item in figures[:ARTICLE_STYLE_MAX_IMAGE_TOKENS] if item.get("token")]
    body = insert_article_tokens(body, tokens)
    if not body.strip() or set(audit_wechat_article_markdown(body)) & (WECHAT_ARTICLE_BLOCKERS | {"missing_h1"}):
        return None
    return body, bound


def translated_excerpt(markdown: str, figures: list[dict], title: str) -> str:
    """Use intact sentences from the translated source for the shorter WeChat edition."""
    lines = markdown.splitlines()
    summary_heading = re.compile(r"^#{1,6}\s*(?:执行摘要|内容摘要|摘要|概要|主要发现|关键发现|executive summary|abstract)\s*$", re.I)
    start = next((i + 1 for i, line in enumerate(lines) if summary_heading.match(line.strip())), 0)
    blocks, count = [], 0
    for line in lines[start:]:
        text = line.strip()
        if not text or text.startswith(("#", "|", "<", "[[", "![")) or is_noise_line(text):
            continue
        if not re.search(r"[。！？.!?]", text) or len(text) < 20:
            continue
        sentences = re.findall(r".+?(?:[。！？]+[”’」）]?|[.!?]+(?=\s|$)|$)", text)
        for sentence in sentences:
            if count + len(sentence) > 850 and blocks:
                break
            blocks.append(sentence.strip())
            count += len(sentence)
        if count >= 650:
            break
    if not blocks:
        blocks = [line.strip() for line in lines if line.strip() and not line.startswith(("#", "![", "[["))][:2]
    tokens = [item["token"] for item in figures[:ARTICLE_STYLE_MAX_IMAGE_TOKENS]]
    return insert_article_tokens("# " + title + "\n\n" + "\n\n".join(blocks), tokens)


DEFAULT_MAX_IMAGES_PER_REPORT = 28


def prepare_report_document(report_dir: Path, report_out_dir: Path, source_path: Path, source_title: str,
                            max_images: int = DEFAULT_MAX_IMAGES_PER_REPORT):
    """Use identical source text, figure tokens and edition rules in prefill and final rendering."""
    source_preview = ""
    if source_path.exists():
        source_preview = source_path.read_text(encoding="utf-8", errors="ignore")[:1600]
    institution_name = infer_institution_name(report_dir.name, source_title, source_preview)
    article_style = is_public_or_consulting_report(report_dir, source_title, source_preview)
    edition = edition_for_report(report_dir)
    full_translation = False
    if edition is not None:
        from kc_commentary import KC_COMMENTARY_START
        full_translation = edition >= KC_COMMENTARY_START
    if article_style and not full_translation:
        log(f"  Using article-style rewrite and strict chart filtering for {institution_name or report_dir.name}")

    clean_md, figures = prepare_clean_markdown(
        report_dir,
        report_out_dir,
        max_images,
        strict_chart_images=article_style,
        **({"preserve_source": True} if full_translation else {}),
    )
    return clean_md, figures, institution_name, article_style, edition, full_translation


def process_report(report_dir: Path, out_dir: Path, index: int, args: argparse.Namespace) -> dict[str, Any]:
    extraction = resolve_extraction_source(report_dir)
    source_title = report_title(report_dir, getattr(args, "original_titles", None))
    report_out_dir = out_dir / f"{index:02d}-{slug(report_dir.name)}"
    report_out_dir.mkdir(parents=True, exist_ok=True)
    args._translation_source_fallbacks = []
    args._translation_diagnostics_path = report_out_dir / 'translation_fallbacks.json'
    from offline_translation import atomic_json
    atomic_json(args._translation_diagnostics_path, {'untranslated_unit_count': 0, 'fallbacks': []})
    log(f"Processing report {index}: {source_title}")

    clean_md, figures, institution_name, article_style, edition, full_translation = prepare_report_document(
        report_dir, report_out_dir, extraction.path, source_title, args.max_images_per_report,
    )
    (report_out_dir / "source_clean.md").write_text(clean_md, encoding="utf-8")
    (report_out_dir / "figure_manifest.json").write_text(json.dumps(figures, ensure_ascii=False, indent=2), encoding="utf-8")

    cache_root = Path(os.environ.get("REPORT_TRANSLATION_CACHE_DIR", str(out_dir / ".translation_cache")))
    if extraction.cache_namespace():
        cache_root = cache_root / extraction.cache_namespace()
    args._generation_cache_dir = cache_root / "editorial"
    original_status = report_dir / "status.json"
    prior = json.loads(original_status.read_bytes()) if original_status.is_file() else {}
    source_translation = None

    def pdf_without_wechat(field, match, *, reason=JEFFERIES_SKIP_REASON):
        # Keep a complete report translation. Never substitute an old WeChat excerpt
        # for the PDF when replaying an excluded report.
        for name in ("wechat_article.md", "wechat_flash.json"):
            (report_out_dir / name).unlink(missing_ok=True)
        text = source_translation
        if text is None:
            offline_translator(args, cache_root / "hymt")
            text = translate_markdown(clean_md, args, preserve_source=True)
        title = first_heading(text, source_title)
        fallbacks = list(args._translation_source_fallbacks)
        if fallbacks and not text.startswith("> 部分内容保留原文。\n"):
            text = "> 部分内容保留原文。\n\n" + text
        translated = report_out_dir / "translated.md"
        translated.write_text(text, encoding="utf-8")
        pdf = report_out_dir / f"portal_translated_report_{index:02d}.pdf"
        render_pdf(text, figures, pdf, title)
        with pdf.open("rb") as stream:
            pdf_digest = hashlib.file_digest(stream, "sha256").hexdigest()
        status = {
            **extraction.identity(), "global_index": index, "source_report_dir": str(report_dir),
            "source_title": source_title, "title": title, "institution_name": institution_name,
            "wechat_routing_source_name": routing_source_name(report_dir),
            "wechat_skip_reason": reason,
            "wechat_skip_evidence": {"field": field, "matched_text": match, "source_sha256": extraction.sha256},
            "source_clean": "source_clean.md", "translated_markdown": translated.name,
            "pdf": pdf.name, "translated_pdf_sha256": pdf_digest,
            "translated_markdown_sha256": hashlib.sha256(translated.read_bytes()).hexdigest(),
            "body_provider": offline_translation_provider(), "translation_model": offline_translator(args).model_id,
            "figure_count": len(figures), "article_style": False, "untranslated_unit_count": len(fallbacks),
            "translation_fallbacks": fallbacks, "translation_notice": "部分内容保留原文" if fallbacks else "",
        }
        atomic_json(report_out_dir / "translation_status.json", status)
        return {**status, "output_dir": str(report_out_dir), "pdf_path": str(pdf)}

    match = jefferies_wechat_match(
        report_dir.name, source_title, routing_source_name(report_dir), institution_name,
        Path(str(prior.get("source_pdf") or "")).name,
        {k: prior.get(k) for k in ("institution_name", "bank_name", "bank_code", "source_url",
                                   "title", "source_title", "original_filename", "original_report_name",
                                   "source_report_original_name", "wechat_routing_source_name")},
        extraction.path.read_text(encoding="utf-8", errors="replace"),
    )
    if match:
        return pdf_without_wechat("source", match)
    if prior.get("wechat_skip_reason") == JEFFERIES_SKIP_REASON:
        from wechat_generation_result import valid_wechat_skip
        if valid_wechat_skip(report_dir, prior):
            evidence = prior["wechat_skip_evidence"]
            return pdf_without_wechat(evidence["field"], evidence["matched_text"])
    # A fixing note is excluded from WeChat even when its upstream Flash text exists.
    # Translate the original without reusing that text or changing its screening result.
    if match := nomura_fixing_title_match(source_title, institution_name):
        return pdf_without_wechat("source_title", match, reason=NOMURA_WECHAT_SKIP_REASON)
    import wechat_flash_producer as flash
    offline = getattr(args, "offline_only", False)
    flash_result = None
    use_flash = flash.enabled() and full_translation and (
        not offline or bool(prior.get("paid_primary_flash"))
        or any((directory / "wechat_flash.json").is_file() for directory in (report_dir, report_out_dir))
    )
    reused = reusable_upstream_editorial(report_dir, figures) if (article_style or full_translation) and not use_flash else None
    reuse_source_excerpt = False
    if full_translation:
        offline_translator(args, cache_root / "hymt")
        source_translation = translate_markdown(clean_md, args, preserve_source=True)
        if match := jefferies_wechat_match(source_translation):
            return pdf_without_wechat("generated_wechat_body", match)
        reuse_source_excerpt = bool(reused and prior.get("wechat_source_excerpt_edition") == edition.isoformat())
        if use_flash:
            flash_result = flash.reading(report_dir, report_out_dir, extraction.path.read_text(encoding="utf-8"),
                                        source_title, institution_name, prior, offline=offline,
                                        cache_dir=cache_root / "editorial")
            translated_md = flash_result["markdown"]
        elif reuse_source_excerpt:
            translated_md = reused[0]
        else:
            translated_md = attributed_excerpt(translated_excerpt(source_translation, figures, source_title), institution_name)
    elif reused:
        translated_md = reused[0]
        log("  Reused verified upstream WeChat body and title without another editorial request")
    elif article_style:
        translated_md = generate_article_style_markdown(clean_md, source_title, institution_name, figures, args)
    else:
        # Report text stays with private report outputs; never put this memo in
        # the shared public model cache used by GitHub Actions.
        offline_translator(args, cache_root / "hymt")
        translated_md = translate_markdown(clean_md, args)
    if match := jefferies_wechat_match(translated_md):
        return pdf_without_wechat("generated_wechat_body", match)
    if flash_result:
        title_decision = flash.title_metadata(flash_result)["wechat_title_decision"]
        display_title = flash_result["title"]
        if match := jefferies_wechat_match(display_title):
            return pdf_without_wechat("generated_wechat_title", match)
        stock_changes, title_stock_changes, stock_changes_after_title = [], [], []
    else:
        translated_md, stock_changes = sanitize_wechat_stock_language(translated_md)
        if reused:
            display_title, title_decision = reused[1].title, {**reused[1].decision, "upstream_editorial_reused": True}
        else:
            display_title, title_decision = wechat_title_from_filename(
                source_title,
                translated_md,
                institution_name,
                args,
                editorial=article_style and not (full_translation and getattr(args, "offline_only", False)),
            )
        if match := jefferies_wechat_match(display_title):
            return pdf_without_wechat("generated_wechat_title", match)
        display_title, title_stock_changes = sanitize_wechat_stock_language(display_title, strict_wording=False)
        title_before_neutralization = display_title
        display_title, title_neutralization_changes = ensure_publishable_neutral_title(
            display_title,
            institution_name,
            source_title,
            evidence_text=translated_md,
        )
        if title_neutralization_changes:
            log(
                "  [title-neutralizer] "
                f"{title_before_neutralization[:80]} -> {display_title[:80]} "
                f"({', '.join(title_neutralization_changes)})"
            )
            title_decision["pre_neutralization_title"] = title_before_neutralization
            title_decision["pre_neutralization_selection_reason"] = title_decision.get("selection_reason", "")
            title_decision["selection_reason"] = "deterministic_neutralization"
            title_decision["neutralization_changes"] = title_neutralization_changes
            title_decision["selected_title"] = display_title
        title_decision["final_title_after_wording_guard"] = display_title
        translated_md = replace_first_heading(translated_md, display_title)
        translated_md, stock_changes_after_title = sanitize_wechat_stock_language(
            translated_md,
            strict_h1_wording=False,
        )
    source_fallbacks = list(args._translation_source_fallbacks)
    if source_fallbacks and not full_translation:
        heading, separator, rest = translated_md.partition('\n')
        translated_md = heading + separator + '\n> 部分内容保留原文。\n' + rest
    translated_path = report_out_dir / "translated.md"
    wechat_binding = None
    if full_translation:
        if source_fallbacks:
            source_translation = "> 部分内容保留原文。\n\n" + source_translation
        translated_path.write_text(source_translation, encoding="utf-8")
        reused_commentary = reuse_source_excerpt and prior.get("kc_commentary_edition") == edition.isoformat()
        if not flash_result and not reused_commentary and not offline:
            from kc_commentary import enrich_kc_commentary
            cache = cache_root / "editorial" / extraction.sha256 / "kc_commentary.json"
            receipt = report_dir / "kc_commentary.json"
            if not receipt.exists() and cache.is_file():
                shutil.copyfile(cache, receipt)
            translated_md = enrich_kc_commentary(translated_md, source_text=clean_md, source_title=source_title,
                institution=institution_name or "", report_dir=report_dir, api_key=os.getenv("DEEPSEEK_API_KEY", ""),
                base_url=args.deepseek_base_url, model=args.model, edition_date=edition,
                source_url=original_report_url(prior, getattr(args, "original_urls", None)))
            if receipt.is_file():
                cache.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(receipt, cache)
        if match := jefferies_wechat_match(translated_md):
            return pdf_without_wechat("wechat_commentary", match)
        wechat_binding = write_wechat_edition(report_out_dir, translated_md, preserve_body=True) if flash_result else write_wechat_edition(report_out_dir, translated_md)
    else:
        translated_path.write_text(translated_md, encoding="utf-8")

    output_pdf = report_out_dir / f"portal_translated_report_{index:02d}.pdf"
    render_pdf(source_translation if full_translation else translated_md, figures, output_pdf, display_title)

    status = {
        "global_index": index,
        "source_report_dir": str(report_dir),
        "wechat_routing_source_name": routing_source_name(report_dir),
        **extraction.identity(),
        "title": display_title,
        "source_title": source_title,
        "wechat_title_source": "verified_upstream_filename_title" if reused else "source_filename_weighted_finetune" if article_style else "offline_filename_translation",
        "body_provider": "upstream-editorial-cache" if reused else "deepseek-editorial" if article_style else offline_translation_provider(),
        "translation_model": reused[1].model if reused else args.model if article_style else offline_translator(args).model_id,
        "title_provider": "upstream-editorial-cache" if reused else "deepseek-editorial" if article_style and getattr(args, "title_refine", True) else "deterministic" if article_style else offline_translation_provider(),
        "wechat_title_decision": title_decision,
        "source_clean": "source_clean.md",
        "translated_markdown": "translated.md",
        "pdf": output_pdf.name,
        "figure_count": len(figures),
        "institution_name": institution_name,
        "article_style": article_style,
        "untranslated_unit_count": len(source_fallbacks),
        "translation_fallbacks": source_fallbacks,
        "translation_notice": "部分内容保留原文" if source_fallbacks else "",
        "upstream_editorial_binding": reused[1].binding if reused else None,
        "stock_language_sanitized": stock_changes[:40] + title_stock_changes[:20] + stock_changes_after_title[:20],
    }
    if full_translation:
        with output_pdf.open("rb") as pdf_file:
            pdf_digest = hashlib.file_digest(pdf_file, "sha256").hexdigest()
        status.update(wechat_edition_files=wechat_binding, translated_pdf_sha256=pdf_digest,
                      body_provider=offline_translation_provider(),
                      translation_model=offline_translator(args).model_id,
                      wechat_body_provider="upstream-editorial-cache" if reuse_source_excerpt else "translated-source-excerpt")
    if flash_result:
        status.update(flash.title_metadata(flash_result), title_provider=flash_result["model"],
                      wechat_body_provider=flash_result["model"])
    (report_out_dir / "translation_status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**status, "output_dir": str(report_out_dir), "pdf_path": str(output_pdf)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Render Portal-branded Chinese translation PDFs from MinerU report outputs.")
    parser.add_argument("--dropbox-output-root", default="xhs_notes/dropbox")
    parser.add_argument("--date-folder", default="latest")
    parser.add_argument("--output-root", default="portal_translated_reports")
    parser.add_argument("--model", default=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"))
    parser.add_argument("--deepseek-base-url", default=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
    parser.add_argument("--max-reports", default="1")
    parser.add_argument("--report-offset", type=int, default=0)
    parser.add_argument("--source-manifest", type=Path, help="Institution intake manifest used to identify the original publication")
    parser.add_argument("--report-plan", type=Path,
                        help="Private deterministic Dropbox report selection manifest")
    parser.add_argument("--institution-report-plan", type=Path, help="Frozen Institution report selection")
    parser.add_argument("--translation-shard-index", type=int, default=0)
    parser.add_argument("--report-global-index", type=int, help="Resume one report in its original Daily PDF shard")
    parser.add_argument("--max-seconds", type=int, default=0,
                        help="Soft processing budget; retain partial segment checkpoints on expiry")
    parser.add_argument("--offline-only", action="store_true",
                        help="Reject all paid editorial calls; reuse bound articles or translate locally")
    parser.add_argument("--chunk-chars", type=int, default=7200)
    parser.add_argument("--max-images-per-report", type=int, default=DEFAULT_MAX_IMAGES_PER_REPORT)
    parser.add_argument("--deepseek-timeout", type=int, default=300)
    parser.add_argument("--deepseek-retries", type=int, default=3)
    parser.add_argument("--exclude-institutions", default="",
                        help="Comma list of institution keys to skip entirely, e.g. rand,brookings.")
    parser.add_argument("--include-institutions", default="",
                        help="Comma list of institution keys/names to keep, e.g. bis,imf.")
    parser.add_argument("--no-title-refine", dest="title_refine", action="store_false",
                        help="Skip filename-anchored DeepSeek fine-tuning and use the deterministic filename fallback.")
    parser.set_defaults(title_refine=True)
    parser.add_argument("--title-guard", action="store_true",
                        help="Audit and deterministically neutralize evaluative, military, or political WeChat titles without dropping reports.")
    args = parser.parse_args()
    args.original_urls = original_report_urls(args.source_manifest)
    args.original_titles = original_report_titles(args.source_manifest)

    max_reports = parse_selection_limit(args.max_reports, "--max-reports")
    if args.report_offset < 0:
        raise ValueError("--report-offset must be non-negative")
    root = Path(args.dropbox_output_root)
    date_dir = latest_date_dir(root) if args.date_folder == "latest" else root / args.date_folder
    if not date_dir.exists():
        raise RuntimeError(f"Date folder not found: {date_dir}")

    all_reports = find_report_dirs(date_dir)
    if not all_reports:
        raise RuntimeError(f"No report outputs with verified extraction Markdown found under {date_dir}")
    input_report_count = len(all_reports)
    institution_exclusions: list[dict[str, str]] = []

    included_cn = parse_institution_filter(args.include_institutions)
    if included_cn:
        kept: list[Path] = []
        for report_dir in all_reports:
            institution = infer_institution_name(report_dir.name)
            if institution in included_cn:
                kept.append(report_dir)
            else:
                institution_exclusions.append({"source_report_dir": str(report_dir),
                                               "institution_name": institution or "", "reason": "outside_include_filter"})
                log(f"Skipping institution report outside include filter ({institution or 'unknown'}): {report_dir.name}")
        all_reports = kept
        if not all_reports:
            raise RuntimeError(f"No reports under {date_dir} matched --include-institutions={args.include_institutions}")

    excluded_cn = {
        INSTITUTION_KEY_TO_CN.get(key.strip().lower(), key.strip())
        for key in (args.exclude_institutions or "").split(",") if key.strip()
    }
    if excluded_cn:
        kept: list[Path] = []
        for report_dir in all_reports:
            institution = infer_institution_name(report_dir.name)
            if institution and institution in excluded_cn:
                institution_exclusions.append({"source_report_dir": str(report_dir),
                                               "institution_name": institution, "reason": "excluded_institution"})
                log(f"Excluding institution report ({institution}): {report_dir.name}")
            else:
                kept.append(report_dir)
        all_reports = kept
        if not all_reports:
            raise RuntimeError(f"All reports under {date_dir} were excluded by --exclude-institutions={args.exclude_institutions}")

    plan = None
    if args.report_global_index is not None and not args.report_plan:
        raise ValueError("A single report index requires the original Daily plan")
    if args.report_plan or args.institution_report_plan:
        from portal_translation_shards import load_plan, selected_reports
        if args.report_offset or args.include_institutions or args.exclude_institutions:
            raise ValueError("Report-plan selection cannot be combined with offset/institution filters")
        if args.report_plan and args.institution_report_plan:
            raise ValueError("Select one report plan")
        plan = load_plan(args.institution_report_plan or args.report_plan, institution=bool(args.institution_report_plan))
        selected_entries = selected_reports(plan, args.translation_shard_index, date_dir)
        if args.report_global_index is not None:
            selected_entries = [entry for entry in selected_entries if entry[0] == args.report_global_index]
            if len(selected_entries) != 1:
                raise ValueError("Report index does not belong to the requested PDF shard")
        selected = [directory for _, directory in selected_entries]
    elif max_reports is None:
        selected = all_reports[args.report_offset :]
        selected_entries = list(enumerate(selected, 1))
    else:
        selected = all_reports[args.report_offset : args.report_offset + max_reports]
        selected_entries = list(enumerate(selected, 1))
    if not selected:
        raise RuntimeError(f"Report offset {args.report_offset} selected no reports from {len(all_reports)} available reports")

    out_dir = Path(args.output_root) / date_dir.name
    out_dir.mkdir(parents=True, exist_ok=True)
    log(f"Selected {len(selected)} of {len(all_reports)} reports from {date_dir}")

    summary: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []
    class TranslationDeadline(BaseException):
        pass

    def deadline_expired(_signum, _frame):
        # BaseException deliberately bypasses per-segment retry handlers.
        raise TranslationDeadline()

    previous_alarm = None
    if args.max_seconds > 0:
        previous_alarm = signal.signal(signal.SIGALRM, deadline_expired)
        signal.setitimer(signal.ITIMER_REAL, args.max_seconds)
    for idx, report_dir in selected_entries:
        try:
            if args.title_guard:
                title = report_title(report_dir)
                issues = wechat_title_neutrality_issues(title)
                if issues:
                    log(
                        "Title will be neutralized while keeping the report: "
                        f"{title} ({', '.join(issues)})"
                    )
            summary.append(process_report(report_dir, out_dir, idx, args))
        except TranslationDeadline:
            if plan and os.environ.get("GITHUB_ACTIONS") == "true":
                print("::error::PDF translation time budget exhausted", flush=True)
            log("Translation processing budget exhausted; retaining completed segment checkpoints for rerun")
            failures.append({"source_report_dir": str(report_dir), "error": "translation_time_budget_exhausted"})
            break
        except Exception as exc:
            log(f"ERROR processing {report_dir}: {exc}")
            failures.append({"source_report_dir": str(report_dir), "error": str(exc)})
            if len(selected) == 1 and not plan:
                raise

    if args.max_seconds > 0:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_alarm)

    payload = {
        "date_folder": date_dir.name,
        "input_report_count": input_report_count,
        "include_institutions": sorted(included_cn),
        "exclude_institutions": sorted(excluded_cn),
        "institution_excluded_count": len(institution_exclusions),
        "institution_exclusions": institution_exclusions,
        "max_reports": "all" if max_reports is None else max_reports,
        "selected_count": len(selected),
        "successful_count": len(summary),
        "title_neutralized_count": sum(
            1
            for item in summary
            if (item.get("wechat_title_decision") or {}).get("neutralization_changes")
        ),
        # Retained for readers of older summaries. Title sensitivity now causes
        # deterministic rewriting, never article suppression.
        "sensitive_skipped_count": 0,
        "sensitive_skipped": [],
        "failures": failures,
        "reports": summary,
    }
    summary_name = "translation_summary.json"
    if plan:
        payload.update(plan_sha256=plan["plan_sha256"], translation_shard_index=args.translation_shard_index)
        summary_name = f"translation_shard_{args.translation_shard_index}.json"
    (out_dir / summary_name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if not summary:
        return 2
    log(
        f"Done. Generated {len(summary)} translated report PDF(s) under {out_dir} "
        f"(neutralized {payload['title_neutralized_count']} title(s))."
    )
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise
