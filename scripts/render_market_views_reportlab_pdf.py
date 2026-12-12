#!/usr/bin/env python3
"""Fast PDF renderer for market view summaries.

ReportLab embeds the reading and heading fonts with no TeX installation.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from finalize_outputs import sanitize_text
import re
from pathlib import Path
from typing import Any
from market_views_edition import front_page_items, restore_archived_sections, view_lines
from market_views_publication_budget import MAX_PAGES, bound_roundups, concise

try:
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import (
        BaseDocTemplate,
        CondPageBreak,
        Frame,
        HRFlowable,
        Image,
        KeepTogether,
        PageBreak,
        PageTemplate,
        Paragraph,
        Spacer,
    )
    from reportlab.platypus.tableofcontents import TableOfContents
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"Missing reportlab dependency: {exc}. Please pip install reportlab.")


DISCLAIMER_TEXT = """This community is a paid learning and information-sharing community created for general educational purposes only. The membership fee is charged solely for access to community discussions, educational content, organization, and operational costs. It is not an advisory fee, management fee, performance fee, brokerage fee, or compensation for personalized financial, investment, legal, tax, or professional advice.

I participate and share information solely as an individual and for educational discussion among community members. I am not acting as a financial adviser, investment adviser, broker, dealer, portfolio manager, legal adviser, tax adviser, accountant, fiduciary, or any other licensed professional adviser. Nothing shared in this community constitutes, and should not be interpreted as, financial advice, investment advice, legal advice, tax advice, a recommendation, solicitation, offer, endorsement, instruction, or guarantee to buy, sell, hold, short, trade, or invest in any security, cryptocurrency, fund, derivative, strategy, or other financial product.

All content shared in this community, including messages, discussions, links, files, charts, examples, market commentary, watchlists, AI-generated or AI-polished summaries, and third-party materials, is general, impersonal, and educational in nature. It does not take into account any individual's financial situation, investment objectives, risk tolerance, investment horizon, liquidity needs, tax status, legal restrictions, or suitability requirements. No content should be relied upon as suitable for any specific person, account, portfolio, or financial decision.

Information shared in this community may be incomplete, inaccurate, outdated, speculative, AI-generated, AI-edited, or based on third-party internet sources that have not been independently verified. I make no representation or warranty as to the accuracy, completeness, timeliness, reliability, or suitability of any information shared.

Financial markets involve substantial risk, including the possible loss of principal. Past performance, historical data, hypothetical examples, simulated results, backtests, personal opinions, or educational examples do not guarantee future results. Each member is solely responsible for conducting their own research, exercising independent judgment, and making their own decisions. Before making any financial, investment, legal, or tax decision, members should consult qualified and licensed professionals.

Participation in this community, payment of any membership fee, or communication with me or other members does not create any adviser-client, fiduciary, professional, contractual, agency, partnership, employment, or other advisory relationship. By joining or participating in this community, you acknowledge and agree that you are solely responsible for your own decisions, actions, transactions, profits, losses, risks, and consequences, and that I shall not be liable for any direct, indirect, incidental, consequential, financial, legal, tax, or other loss or damage arising from or related to any content, discussion, information, or material shared in this community."""

ROUNDUP_SOURCE_ORDER = ["bank_research", "consulting", "institution"]
EXTERNAL_SOURCE_GROUPS = {"institution", "consulting"}


def original_source_coverage_sentence(reports: dict[str, dict[str, Any]]) -> str:
    """Describe retained original bindings without double counting summaries."""
    aliases = sum(len(report.get("source_aliases") or []) for report in reports.values())
    if not aliases:
        return ""
    return (
        f"原文件共 {len(reports) + aliases} 份，覆盖 {len(reports)} 份独立研究内容；"
        f"{aliases} 份同内容原文件保留来源绑定，正文只计一次。"
    )
SOURCE_GROUP_LABELS = {
    "bank_research": "投行/券商",
    "consulting": "战略咨询",
    "institution": "智库/国际机构",
}
BANK_ALIAS_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("GS", ("goldman sachs", "goldman", "高盛", "gs")),
    ("JPM", ("jpmorgan", "jp morgan", "摩根大通", "jpm")),
    ("MS", ("morgan stanley", "摩根士丹利", "ms")),
    ("BofA", ("bank of america", "bofa", "美银")),
    ("Citi", ("citigroup", "citi", "花旗")),
    ("UBS", ("ubs", "瑞银")),
    ("DB", ("deutsche bank", "deutsche", "德银", "db")),
    ("NOM", ("nomura", "野村", "nom")),
    ("Bernstein", ("bernstein", "伯恩斯坦")),
    ("Barclays", ("barclays", "巴克莱")),
    ("Jefferies", ("jefferies", "杰富瑞")),
    ("HSBC", ("hsbc", "汇丰")),
    ("Macquarie", ("macquarie", "麦格理")),
)


def log(message: str) -> None:
    print(message, flush=True)


def latest_date_dir(root: Path) -> Path:
    candidates = [p for p in root.iterdir() if p.is_dir() and re.match(r"^\d{6,8}$", p.name)]
    if not candidates:
        raise RuntimeError(f"No date-named market summary folders found under {root}")
    return max(candidates, key=lambda p: int(p.name))


def register_cjk_font() -> str:
    import io
    import fitz

    pdfmetrics.registerFont(TTFont("MARKET_EMBEDDED_CJK", io.BytesIO(fitz.Font("cjk").buffer)))
    return "MARKET_EMBEDDED_CJK"


def clean_text(value: Any) -> str:
    # Only the final display loses field IDs; source/audit/model inputs retain
    # the exact marker. A visible phrase prevents neighbouring digits joining.
    text = re.sub(r"\[(?:数值待核对:n|漏识数值待核对:s)[0-9]{4,}\]",
                  "（该数值待核对）", str(value or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean_plain(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def image_flowable(path: Path, max_width: float, max_height: float) -> Image | None:
    if not path.exists():
        return None
    try:
        img = Image(str(path))
        ratio = min(max_width / img.imageWidth, max_height / img.imageHeight, 1.0)
        img.drawWidth = img.imageWidth * ratio
        img.drawHeight = img.imageHeight * ratio
        img.hAlign = "CENTER"
        return img
    except Exception as exc:
        log(f"Skip image {path}: {exc}")
        return None


def repo_asset_path(summary_dir: Path, relative_path: str) -> Path:
    candidates = [
        Path(relative_path),
        summary_dir / relative_path,
        summary_dir.parent / relative_path,
        summary_dir.parent.parent / relative_path,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return candidates[0]


def iter_figure_ids(section: dict[str, Any]) -> list[str]:
    ids = section.get("figure_ids") or []
    if not isinstance(ids, list):
        return []
    return [str(x) for x in ids if x]


def report_section_map(summary: dict[str, Any]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for section in summary.get("sections", []) or []:
        heading = clean_plain(section.get("heading") or "未归类")
        for ref_id in section.get("references", []) or []:
            rid = str(ref_id)
            mapping.setdefault(rid, [])
            if heading not in mapping[rid]:
                mapping[rid].append(heading)
    return mapping


def report_source_group(report: dict[str, Any]) -> str:
    value = str(report.get("source_group") or "").strip()
    if value:
        return value
    path = str(report.get("path") or "").lower()
    if "/institutions/" in path:
        return "institution"
    if "/consulting/" in path:
        return "consulting"
    return "bank_research"


def report_source_label(report: dict[str, Any]) -> str:
    group = report_source_group(report)
    return clean_plain(report.get("source_label") or SOURCE_GROUP_LABELS.get(group, group or "未知来源"))


def report_source_name(report: dict[str, Any]) -> str:
    value = clean_plain(report.get("institution_name") or report.get("source_name") or "")
    if value:
        return value
    if report_source_group(report) in EXTERNAL_SOURCE_GROUPS:
        title = clean_plain(report.get("title") or "")
        if "：" in title:
            prefix = title.split("：", 1)[0].strip()
            if 1 <= len(prefix) <= 12:
                return prefix
    return report_source_label(report)


def report_bank_name(report: dict[str, Any]) -> str:
    raw_name = clean_plain(report.get("institution_name") or report.get("source_name") or "")
    title = clean_plain(report.get("title") or "")
    haystack = f"{raw_name} {title[:40]}".lower()
    for alias, keywords in BANK_ALIAS_RULES:
        for keyword in keywords:
            lowered = keyword.lower()
            if lowered == raw_name.lower():
                return alias
            if len(lowered) <= 3:
                if re.search(rf"(?<![a-z0-9]){re.escape(lowered)}(?![a-z0-9])", haystack):
                    return alias
            elif lowered in haystack:
                return alias
    if raw_name:
        return raw_name[:20]
    prefix = re.split(r"[：:]", title, maxsplit=1)[0].strip()
    return prefix[:20] if prefix else "投行"


def external_section_map(summary: dict[str, Any]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    roundup = summary.get("external_roundup") or {}
    if not isinstance(roundup, dict):
        return mapping
    for category in roundup.get("categories") or []:
        if not isinstance(category, dict):
            continue
        heading = clean_plain(category.get("heading") or "外部研究补充")
        for item in category.get("items") or []:
            if not isinstance(item, dict):
                continue
            rid = str(item.get("report_id") or item.get("id") or "")
            if not rid:
                continue
            mapping.setdefault(rid, [])
            label = "外部：" + heading
            if label not in mapping[rid]:
                mapping[rid].append(label)
    return mapping


def combined_categories(report_id: str, main_map: dict[str, list[str]], ext_map: dict[str, list[str]]) -> str:
    values = []
    for category in main_map.get(report_id, []) + ext_map.get(report_id, []):
        if category not in values:
            values.append(category)
    return " / ".join(values or ["未被主题摘要引用"])


def figure_ids_for_report(figures: dict[str, dict[str, Any]], report_id: str, limit: int = 1) -> list[str]:
    matching = [
        fig for fig in figures.values()
        if str(fig.get("report_id") or "") == report_id and fig.get("figure_type") != "external_card"
    ]
    ids: list[str] = []
    for fig in matching:
        fid = str(fig.get("figure_id") or "")
        if fid and fid not in ids:
            ids.append(fid)
        if len(ids) >= limit:
            break
    return ids


def first_signal(text: str, max_chars: int = 96) -> str:
    paragraphs = extract_paragraphs(text, max_paragraphs=3)
    if not paragraphs:
        return "该报告提供了一条需要纳入今日市场判断的新增信号。"
    sentence = re.split(r"(?<=[。.!?！？])\s+", paragraphs[0])[0]
    if len(sentence) > max_chars:
        sentence = sentence[:max_chars].rstrip() + "..."
    return sentence


def fallback_external_roundup(reports: dict[str, dict[str, Any]], figures: dict[str, dict[str, Any]]) -> dict[str, Any]:
    items = []
    for report_id, report in reports.items():
        if report_source_group(report) not in EXTERNAL_SOURCE_GROUPS:
            continue
        items.append({
            "report_id": report_id,
            "institution": report_source_name(report),
            "title": clean_plain(report.get("title") or ""),
            "signal": first_signal(report.get("extract") or report.get("digest") or ""),
            "market_relevance": "用于补充投行观点之外的政策、产业、地缘或长期结构变量。",
            "figure_ids": figure_ids_for_report(figures, report_id, limit=1),
        })
        if len(items) >= 24:
            break
    return {
        "title": "外部机构与咨询信号",
        "summary": "这些来源用于补充投行观点之外的政策、产业、地缘和长期结构变量。",
        "categories": [{"heading": "外部研究补充", "items": items}] if items else [],
    }


def external_roundup(summary: dict[str, Any], reports: dict[str, dict[str, Any]], figures: dict[str, dict[str, Any]]) -> dict[str, Any]:
    roundup = summary.get("external_roundup")
    if not isinstance(roundup, dict) or not isinstance(roundup.get("categories"), list) or not roundup.get("categories"):
        return fallback_external_roundup(reports, figures)
    clean_categories: list[dict[str, Any]] = []
    item_total = 0
    for category in roundup.get("categories") or []:
        if not isinstance(category, dict):
            continue
        items = []
        for item in category.get("items") or []:
            if not isinstance(item, dict) or item_total >= 24:
                continue
            report_id = str(item.get("report_id") or item.get("id") or "")
            report = reports.get(report_id)
            if not report or report_source_group(report) not in EXTERNAL_SOURCE_GROUPS:
                continue
            fig_ids = [str(fid) for fid in (item.get("figure_ids") or []) if str(fid)]
            if not fig_ids:
                fig_ids = figure_ids_for_report(figures, report_id, limit=1)
            items.append({
                "report_id": report_id,
                "institution": clean_plain(item.get("institution") or report_source_name(report)),
                "title": clean_plain(item.get("title") or report.get("title") or ""),
                "signal": clean_plain(item.get("signal") or first_signal(report.get("extract") or report.get("digest") or "")),
                "market_relevance": clean_plain(item.get("market_relevance") or "用于补充投行观点之外的政策、产业、地缘或长期结构变量。"),
                "figure_ids": fig_ids[:2],
            })
            item_total += 1
        if items:
            clean_categories.append({"heading": clean_plain(category.get("heading") or "外部研究补充"), "items": items})
    if not clean_categories:
        return fallback_external_roundup(reports, figures)
    return {
        "title": clean_plain(roundup.get("title") or "外部机构与咨询信号"),
        "summary": clean_plain(roundup.get("summary") or "这些来源用于补充投行观点之外的政策、产业、地缘和长期结构变量。"),
        "categories": clean_categories,
    }


def source_roundup_map(source_roundups: list[dict[str, Any]]) -> dict[str, list[str]]:
    mapping: dict[str, list[str]] = {}
    for roundup in source_roundups:
        if not isinstance(roundup, dict):
            continue
        source_title = clean_plain(roundup.get("title") or SOURCE_GROUP_LABELS.get(str(roundup.get("source_group") or ""), "来源"))
        for theme in roundup.get("themes") or []:
            if not isinstance(theme, dict):
                continue
            heading = clean_plain(theme.get("heading") or "未归类")
            label = f"{source_title} / {heading}"
            for ref_id in theme.get("references") or []:
                rid = str(ref_id)
                mapping.setdefault(rid, [])
                if label not in mapping[rid]:
                    mapping[rid].append(label)
    return mapping


def fallback_source_roundup(source_group: str, reports: dict[str, dict[str, Any]], figures: dict[str, dict[str, Any]]) -> dict[str, Any]:
    source_reports = [(rid, report) for rid, report in reports.items() if report_source_group(report) == source_group]
    label = SOURCE_GROUP_LABELS.get(source_group, source_group)
    if not source_reports:
        return {"source_group": source_group, "title": label, "summary": "今日暂无新增报告。", "themes": []}

    refs = [rid for rid, _ in source_reports]
    bullet_limit = len(source_reports) if source_group in EXTERNAL_SOURCE_GROUPS else min(10, len(source_reports))
    bullets = [first_signal(report.get("extract") or report.get("digest") or "") for _, report in source_reports[:bullet_limit]]
    figure_ids: list[str] = []
    for rid, _ in source_reports:
        for fig_id in figure_ids_for_report(figures, rid, limit=1):
            if fig_id not in figure_ids:
                figure_ids.append(fig_id)
            if len(figure_ids) >= 3:
                break
        if len(figure_ids) >= 3:
            break
    return {
        "source_group": source_group,
        "title": label,
        "summary": f"今日纳入 {len(source_reports)} 篇，折叠为一个来源板块。",
        "themes": [{
            "heading": "今日主线",
            "thesis": "用于观察该来源今日最集中的叙事、数据和边际变化。",
            "bullets": bullets,
            "figure_ids": figure_ids,
            "references": refs,
        }],
    }


def source_roundups(summary: dict[str, Any], reports: dict[str, dict[str, Any]], figures: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    raw_roundups = summary.get("source_roundups")
    raw_by_group: dict[str, dict[str, Any]] = {}
    if isinstance(raw_roundups, list):
        for raw in raw_roundups:
            if not isinstance(raw, dict):
                continue
            group = str(raw.get("source_group") or "")
            if group in ROUNDUP_SOURCE_ORDER and group not in raw_by_group:
                raw_by_group[group] = raw

    normalized: list[dict[str, Any]] = []
    for group in ROUNDUP_SOURCE_ORDER:
        raw = raw_by_group.get(group)
        if not raw:
            normalized.append(fallback_source_roundup(group, reports, figures))
            continue
        themes = []
        source_ids = {rid for rid, report in reports.items() if report_source_group(report) == group}
        for theme in raw.get("themes") or []:
            if not isinstance(theme, dict):
                continue
            refs = [str(ref) for ref in (theme.get("references") or []) if str(ref) in source_ids]
            fig_ids = [str(fig_id) for fig_id in (theme.get("figure_ids") or []) if str(fig_id) in figures]
            bullets = [clean_plain(bullet) for bullet in (theme.get("bullets") or []) if clean_plain(bullet)]
            if refs or bullets:
                themes.append({
                    "heading": clean_plain(theme.get("heading") or "未命名主题"),
                    "thesis": clean_plain(theme.get("thesis") or ""),
                    "bullets": bullets[:6],
                    "figure_ids": fig_ids[:3],
                    "references": refs,
                })
        if not themes and source_ids:
            normalized.append(fallback_source_roundup(group, reports, figures))
            continue
        roundup = {
            "source_group": group,
            "title": clean_plain(raw.get("title") or SOURCE_GROUP_LABELS.get(group, group)),
            "summary": clean_plain(raw.get("summary") or ""),
            "themes": themes,
        }
        if not source_ids:
            roundup["summary"] = "今日暂无新增报告。"
        elif not roundup["summary"]:
            roundup["summary"] = f"今日纳入 {len(source_ids)} 篇，整合为 {len(themes)} 个主题。"
        missing = [rid for rid in source_ids if rid not in source_roundup_map([roundup])]
        if missing:
            themes.append({
                "heading": "补充信号",
                "thesis": "以下观点补齐本来源中尚未进入前述主题的新增研究。",
                "bullets": [first_signal(reports[rid].get("extract") or reports[rid].get("digest") or "", max_chars=130) for rid in missing],
                "figure_ids": [],
                "references": missing,
            })
        normalized.append(roundup)
    return normalized


def clean_list(value: Any, limit: int = 0) -> list[str]:
    if not isinstance(value, list):
        return []
    items = [clean_plain(item) for item in value if clean_plain(item)]
    return items[:limit] if limit > 0 else items


def fallback_bank_view(report_id: str, report: dict[str, Any]) -> dict[str, Any]:
    view = first_signal(report.get("extract") or report.get("digest") or "", max_chars=180)
    title = clean_plain(report.get("title") or "")
    if view == title or title.startswith(view):
        paragraphs = extract_paragraphs(report.get("extract") or report.get("digest") or "", max_paragraphs=4)
        view = next((paragraph for paragraph in paragraphs if paragraph != title and not title.startswith(paragraph)), view)
        if len(view) > 180:
            view = view[:180].rstrip() + "..."
    return {
        "bank": report_bank_name(report),
        "view": view,
        "data_points": [],
        "marginal_change": "",
        "report_ids": [report_id],
    }


def normalized_bank_roundup(
    summary: dict[str, Any],
    reports: dict[str, dict[str, Any]],
    figures: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    bank_ids = {report_id for report_id, report in reports.items() if report_source_group(report) == "bank_research"}
    raw_roundup = summary.get("bank_roundup")
    if not isinstance(raw_roundup, dict) or not isinstance(raw_roundup.get("sections"), list):
        grouped = source_roundups(summary, reports, figures)
        bank_source = next((item for item in grouped if item.get("source_group") == "bank_research"), None)
        bank_source = bank_source or fallback_source_roundup("bank_research", reports, figures)
        sections = []
        for theme in bank_source.get("themes") or []:
            refs = [str(ref) for ref in theme.get("references") or [] if str(ref) in bank_ids]
            sections.append({
                "heading": clean_plain(theme.get("heading") or "投行市场主线"),
                "thesis": clean_plain(theme.get("thesis") or ""),
                "consensus": clean_list(theme.get("bullets") or []),
                "divergences": [],
                "bank_views": [fallback_bank_view(report_id, reports[report_id]) for report_id in refs],
                "data_points": [],
                "figure_ids": [str(fig_id) for fig_id in theme.get("figure_ids") or [] if str(fig_id) in figures][:4],
                "references": refs,
            })
        return {
            "title": "全球投行叙事汇编",
            "summary": clean_plain(bank_source.get("summary") or f"今日纳入 {len(bank_ids)} 篇投行研究。"),
            "sections": sections,
        }

    sections = []
    for raw_section in raw_roundup.get("sections") or []:
        if not isinstance(raw_section, dict):
            continue
        refs = [str(ref) for ref in raw_section.get("references") or [] if str(ref) in bank_ids]
        views = []
        covered: set[str] = set()
        for raw_view in raw_section.get("bank_views") or []:
            if not isinstance(raw_view, dict):
                continue
            view_ids = [
                str(report_id)
                for report_id in raw_view.get("report_ids") or []
                if str(report_id) in bank_ids and (summary.get("synthesis_mode") == "cross-report-v1" or str(report_id) not in covered)
            ]
            if not view_ids:
                continue
            views.append({
                "bank": clean_plain(raw_view.get("bank") or report_bank_name(reports[view_ids[0]])),
                "view": clean_plain(raw_view.get("view") or first_signal(reports[view_ids[0]].get("extract") or "", max_chars=180)),
                "data_points": clean_list(raw_view.get("data_points") or [], 4),
                "marginal_change": clean_plain(raw_view.get("marginal_change") or ""),
                "report_ids": view_ids,
                "sources": raw_view.get("sources") or [],
            })
            covered.update(view_ids)
        for report_id in refs:
            if report_id not in covered and summary.get("synthesis_mode") != "cross-report-v1":
                views.append(fallback_bank_view(report_id, reports[report_id]))
                covered.add(report_id)
        sections.append({
            "heading": clean_plain(raw_section.get("heading") or "投行市场主线"),
            "thesis": clean_plain(raw_section.get("thesis") or ""),
            "consensus": clean_list(raw_section.get("consensus") or raw_section.get("bullets") or [], 6),
            "divergences": clean_list(raw_section.get("divergences") or [], 5),
            "catalysts": clean_list(raw_section.get("catalysts") or [], 4),
            "bank_views": views,
            "data_points": clean_list(raw_section.get("data_points") or [], 10),
            "figure_ids": [str(fig_id) for fig_id in raw_section.get("figure_ids") or [] if str(fig_id) in figures][:4],
            "references": refs,
        })
    return {
        "title": clean_plain(raw_roundup.get("title") or "全球投行叙事汇编"),
        "summary": clean_plain(raw_roundup.get("summary") or f"今日纳入 {len(bank_ids)} 篇投行研究。"),
        "sections": sections,
    }


def normalized_supporting_roundups(
    summary: dict[str, Any],
    reports: dict[str, dict[str, Any]],
    figures: dict[str, dict[str, Any]],
) -> list[dict[str, Any]]:
    raw_supporting = summary.get("supporting_roundups")
    if isinstance(raw_supporting, list):
        grouped = source_roundups({"source_roundups": raw_supporting}, reports, figures)
    else:
        grouped = source_roundups(summary, reports, figures)
    return [roundup for roundup in grouped if roundup.get("source_group") in ("consulting", "institution")]


def coverage_sentence(report_ids: list[Any], reports: dict[str, dict[str, Any]], bank_only: bool = False) -> str:
    valid_reports = []
    for report_id in report_ids:
        report = reports.get(str(report_id))
        if not report or (bank_only and report_source_group(report) != "bank_research"):
            continue
        valid_reports.append(report)
    names: list[str] = []
    for report in valid_reports:
        name = report_bank_name(report) if report_source_group(report) == "bank_research" else report_source_name(report)
        if name and name not in names:
            names.append(name)
    institution_text = "、".join(names[:10])
    if len(names) > 10:
        institution_text += "等"
    suffix = f"；涉及 {institution_text}" if institution_text else ""
    return f"本节综合 {len(valid_reports)} 篇研究{suffix}。"


def extract_paragraphs(text: str, max_paragraphs: int = 5) -> list[str]:
    text = str(text or "").replace("[... middle omitted ...]", " ")
    parts = [clean_plain(part) for part in re.split(r"\n{2,}", text) if clean_plain(part)]
    if len(parts) <= 1:
        parts = [clean_plain(part) for part in re.split(r"(?<=[。.!?！？])\s+", text) if clean_plain(part)]
    return [part for part in parts if len(part) >= 24][:max_paragraphs]


class ResearchText(Paragraph):
    """Include full-width Chinese punctuation in the hanging punctuation rule."""
    def breakLinesCJK(self, maxWidths):
        paragraph = super().breakLinesCJK(maxWidths)
        if paragraph.kind == 0:
            lines = paragraph.lines
            for index in range(1, len(lines)):
                space, words = lines[index]
                if not words or not words[0] or words[0][0] not in "，：；！？%％…》”":
                    continue
                previous, above = lines[index - 1]
                if not above or len(words[0]) == 1:
                    continue
                mark = words[0][0]
                amount = pdfmetrics.stringWidth(mark, self.style.fontName, self.style.fontSize)
                lines[index - 1] = previous - amount, [*above[:-1], above[-1] + mark]
                lines[index] = space + amount, [words[0][1:].lstrip(), *words[1:]]
        return paragraph


class MarketDocTemplate(BaseDocTemplate):
    def afterFlowable(self, flowable: Any) -> None:
        if not isinstance(flowable, Paragraph):
            return
        style_name = getattr(flowable.style, "name", "")
        if style_name == "PortalH1":
            level = 0
            label = flowable.getPlainText()
            key = "section-" + hashlib.sha256((label + str(self.page)).encode()).hexdigest()[:16]
            self.canv.bookmarkPage(key)
            self.canv.addOutlineEntry(label, key, level=level, closed=False)
            self.notify("TOCEntry", (level, clean_text(label), self.page, key))


def page_ranges(pages: list) -> str:
    """Keep late/discrete evidence pages without printing long consecutive lists."""
    ordered = sorted({page for page in pages if type(page) is int and page > 0})
    ranges = []
    for page in ordered:
        if ranges and page == ranges[-1][1] + 1:
            ranges[-1][1] = page
        else:
            ranges.append([page, page])
    return ",".join(str(start) if start == end else f"{start}–{end}" for start, end in ranges)


def require_private_ending(path: Path) -> None:
    import subprocess

    # The tracked JPEG is a neutral placeholder. Compare with HEAD so a future
    # placeholder redesign cannot silently become the subscriber edition.
    placeholder = subprocess.check_output(["git", "show", "HEAD:prompts/zsxq_img.jpg"])
    if path.read_bytes() == placeholder:
        raise RuntimeError("Market Views private ending image was not materialized")


def verify_ending_image(document, path: Path) -> None:
    # ReportLab preserves the original JPEG stream. Check the image actually
    # painted on the last page, ignoring unused resources from earlier pages.
    images = document[-1].get_image_info(xrefs=True)
    if len(images) != 1 or not images[0]["xref"]:
        raise RuntimeError("Expected one visible Market Views ending image")
    if document.extract_image(images[0]["xref"])["image"] != path.read_bytes():
        raise RuntimeError("Market Views final page does not match the publishing image")


def build_pdf(summary_dir: Path, output_pdf: Path, *, _budget_chars: int = 4200) -> None:
    summary = load_json(summary_dir / "market_views_structured.json")
    font = register_cjk_font()
    reports = {item["id"]: item for item in load_json(summary_dir / "report_inputs.json")}
    figures = {
        item["figure_id"]: item
        for item in load_json(summary_dir / "figure_candidates.json")
        if item.get("figure_type") != "external_card"
    }
    bank_roundup = normalized_bank_roundup(summary, reports, figures)
    if summary.get("source_kind") == "ocr-synthesis":
        restore_archived_sections(summary_dir, bank_roundup, reports, figures)
    supporting_roundups = normalized_supporting_roundups(summary, reports, figures)
    bank_roundup, supporting_roundups = bound_roundups(bank_roundup, supporting_roundups,
        module_chars=max(4200, _budget_chars) if summary.get("synthesis_mode") == "cross-report-v1" else _budget_chars,
        figures_per_module=3 if summary.get("synthesis_mode") == "cross-report-v1" else 4)
    cta_path = repo_asset_path(summary_dir, "prompts/zsxq_img.jpg")
    if not cta_path.exists():
        raise RuntimeError(f"Required Market Views ending image is missing: {cta_path}")

    import os
    private_ending = os.environ.get("MARKET_VIEWS_REQUIRE_PRIVATE_ENDING") == "1"
    if private_ending:
        require_private_ending(cta_path)

    # The publisher and the independent daily guard must work on clean Linux runners.
    # ReportLab can embed the TrueType AR PL UMing face, with PyMuPDF as a fallback.
    body = font
    ming = Path("/usr/share/fonts/truetype/arphic/uming.ttc")
    if ming.is_file():
        try:
            pdfmetrics.registerFont(TTFont("MarketMing", str(ming), subfontIndex=0))
            body = "MarketMing"
        except Exception:
            log("Using bundled CJK type for the reading column.")

    navy = colors.HexColor("#132F4A")
    ink = colors.HexColor("#1E2C38")
    muted = colors.HexColor("#4D6170")
    copper = colors.HexColor("#99491E")
    hairline = colors.HexColor("#BFCDD8")
    styles = getSampleStyleSheet()

    def style(name, size, leading, *, face=font, color=ink, **options):
        styles.add(ParagraphStyle(name=name, fontName=face, fontSize=size, leading=leading,
                                  textColor=color, allowWidows=0, allowOrphans=0, **options))

    style("PortalTitle", 40, 46, face="Times-Bold", color=navy, spaceAfter=6)
    style("PortalSubtitle", 16, 24, color=navy, spaceAfter=10)
    style("PortalTocTitle", 13, 18, color=copper, spaceBefore=12, spaceAfter=7, keepWithNext=True)
    style("PortalH1", 17, 24, color=navy, spaceBefore=14, spaceAfter=10, keepWithNext=True)
    style("PortalH2", 14, 20, color=navy, spaceBefore=10, spaceAfter=6, keepWithNext=True)
    style("PortalLead", 12.3, 19.5, face=body, color=navy, spaceAfter=8, wordWrap="CJK")
    style("PortalBody", 11.3, 18.2, face=body, spaceAfter=8, wordWrap="CJK")
    style("PortalLabel", 10.5, 15.5, color=copper, spaceBefore=7, spaceAfter=3, keepWithNext=True)
    style("PortalRef", 9, 13.5, color=muted, spaceAfter=9)
    style("PortalSmall", 9.5, 14.5, color=muted, spaceAfter=5)
    style("PortalCaption", 9, 15, color=muted, spaceAfter=9)
    style("PortalDisclaimer", 9, 13.5, face="Helvetica", color=muted, spaceAfter=8, alignment=TA_LEFT)
    style("PortalCTA", 16, 22, color=navy, alignment=TA_CENTER, spaceAfter=12)
    # ReportLab inserts a separately padded spacer row for every non-zero
    # spaceBefore. Keep a single row per entry so the cover stays together.
    style("PortalTocLevel0", 10.5, 17, color=navy, rightIndent=25)

    issue = summary_dir.name
    if re.fullmatch(r"\d{6}|\d{8}", issue):
        issue = ("20" + issue) if len(issue) == 6 else issue
        issue = f"{issue[:4]}.{issue[4:6]}.{issue[6:]}"

    def draw_page(canvas: Any, doc: Any) -> None:
        canvas.saveState()
        left, right = doc.leftMargin, A4[0] - doc.rightMargin
        top = A4[1] - 39
        canvas.setFillColor(navy)
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawString(left, top, "GLOBAL RESEARCH")
        canvas.setFont("Helvetica", 9)
        canvas.drawRightString(right, top, issue)
        canvas.setStrokeColor(navy)
        canvas.setLineWidth(.75)
        canvas.line(left, top - 10, right, top - 10)
        canvas.setStrokeColor(copper)
        canvas.setLineWidth(2)
        canvas.line(left, top - 10, left + 45, top - 10)
        canvas.setStrokeColor(hairline)
        canvas.setLineWidth(.5)
        canvas.line(left, 49, right, 49)
        canvas.setFillColor(muted)
        canvas.setFont("Times-Italic", 10)
        canvas.drawString(left, 33, "Market Views")
        canvas.setFillColor(navy)
        canvas.setFont("Helvetica-Bold", 9)
        canvas.drawRightString(right, 33, str(doc.page))
        canvas.restoreState()

    doc = MarketDocTemplate(
        str(output_pdf), pagesize=A4, leftMargin=2.4 * cm, rightMargin=2.4 * cm,
        topMargin=64, bottomMargin=61,
        title=clean_text(summary.get("title") or "Market Views"),
    )
    frame = Frame(doc.leftMargin, doc.bottomMargin, doc.width, doc.height, id="normal",
                  leftPadding=0, rightPadding=0, topPadding=0, bottomPadding=0)
    doc.addPageTemplates([PageTemplate(id="main", frames=[frame], onPage=draw_page)])

    story: list[Any] = []
    rendered_figure_ids: list[str] = []

    def append_figures(figure_ids: list[Any], max_count: int) -> None:
        for fid in figure_ids[:max_count]:
            figure = figures.get(str(fid))
            if not figure or str(fid) in rendered_figure_ids:
                continue
            image_path = summary_dir / figure.get("latex_path", "")
            image = image_flowable(image_path, max_width=doc.width, max_height=9.2 * cm)
            if not image:
                continue
            label = clean_plain(figure.get("label") or "")
            context = clean_plain(figure.get("context") or "")
            source = reports.get(figure.get("report_id"), {})
            if re.fullmatch(r"原报告第\s*\d+\s*页", label):
                context = report_bank_name(source)
            elif figure.get("chart_spec"):
                # Reflow verified OCR data as vectors using the current palette.
                # Keep the original PNG and receipt bytes intact for replay.
                from build_market_views_ocr_fallback import chart_drawing, chart_spec
                spec = chart_spec(figure["chart_spec"], figure.get("source_pages", []))
                if spec:
                    image = chart_drawing(spec, include_note=False)
                    ratio = doc.width / image.width
                    image.scale(ratio, ratio)
                    image.width, image.height = doc.width, image.height * ratio
                pages = page_ranges(figure.get("source_pages", []))
                label = report_source_name(source)
                context = f"原报告第 {pages} 页" if pages else ""
                if figure["chart_spec"].get("kind") != "qualitative":
                    context += "  ·  OCR 重绘，数值为近似值"
            number = len(rendered_figure_ids) + 1
            caption = "    ".join(filter(None, [f"图 {number}", label, context]))
            story.append(KeepTogether([
                Spacer(1, 5), HRFlowable(width="100%", thickness=.6, color=hairline),
                Spacer(1, 6), image, Paragraph(clean_text(caption), styles["PortalCaption"]),
            ]))
            rendered_figure_ids.append(str(fid))


    source_counts = {
        group: sum(1 for report in reports.values() if report_source_group(report) == group)
        for group in ROUNDUP_SOURCE_ORDER
    }
    selected_figure_ids = {
        str(figure_id)
        for section in bank_roundup.get("sections") or []
        for figure_id in (section.get("figure_ids") or [])[:4]
    }
    selected_figure_ids.update(
        str(figure_id)
        for roundup in supporting_roundups
        for theme in roundup.get("themes") or []
        for figure_id in (theme.get("figure_ids") or [])[:2]
    )
    if figures and not selected_figure_ids:
        raise RuntimeError(
            "Market Views has MinerU figure candidates, but no figure was selected for the PDF body."
        )
    delivery = summary.get("delivery_coverage") or {}
    inventory = summary.get("source_inventory") or {}
    daily_total = summary.get("expected_source_reports", delivery.get("expected_reports",
                              inventory.get("selected_originals", len(reports))))
    included = delivery.get("included_reports", len(reports))
    daily_missing = daily_total - included
    edition = summary.get("source_kind")
    method = "正文重绘图表" if edition == "ocr-synthesis" else "正文原始图表"
    source_only = (edition == "daily-digest" or summary.get("source_excerpt_edition")
                   or summary.get("synthesis_status") == "mixed_or_deterministic_fallback")
    series = "全球投行研究选读" if not source_only else "研究选读与来源摘录"
    story.append(Paragraph("Market Views", styles["PortalTitle"]))
    story.append(HRFlowable(width="100%", thickness=1.3, color=copper, spaceAfter=8))
    story.append(Paragraph(
        f"{series}    /    已整理 {included}/{daily_total} 份研究    /    {method} {len(selected_figure_ids)} 张",
        styles["PortalRef"],
    ))
    subtitle = summary.get("subtitle", "")
    if subtitle and edition not in {"daily-digest", "ocr-synthesis"} and not subtitle.startswith("今日以 "):
        story.append(Paragraph(clean_text(subtitle), styles["PortalSubtitle"]))
    items = front_page_items(summary, bank_roundup["sections"])
    # Budget the first page using the measured title/abstract, TOC row
    # heights and six points of vertical table padding per entry.
    entries = [section["heading"] for section in bank_roundup["sections"]]
    entries.extend("辅助信号｜" + str(row.get("title") or "") for row in supporting_roundups)
    entries.extend(["覆盖概览", "Disclaimer", "后续观察"])
    toc_style = styles["PortalTocLevel0"]
    room = doc.height - 54 - sum(6 + Paragraph(clean_text(label), toc_style).wrap(doc.width, doc.height)[1]
                                     for label in entries)
    room -= sum(flow.wrap(doc.width, doc.height)[1] + flow.getSpaceAfter() for flow in story)
    for index, item in enumerate(items):
        lead = ResearchText(clean_text(item), styles["PortalLead" if index == 0 else "PortalBody"])
        room -= lead.wrap(doc.width, doc.height)[1] + lead.getSpaceAfter()
        if room < 0 and index:
            break
        story.append(lead)
    story.append(HRFlowable(width="100%", thickness=.7, color=hairline, spaceBefore=6))
    story.append(Paragraph("本期导读", styles["PortalTocTitle"]))
    toc = TableOfContents(dotsMinLevel=-1)
    toc.levelStyles = [styles["PortalTocLevel0"]]
    story.append(toc)
    story.append(PageBreak())

    for section_index, section in enumerate(bank_roundup["sections"]):
        story.append(CondPageBreak(145))
        if section_index:
            story.append(HRFlowable(width="100%", thickness=1, color=navy, spaceBefore=8))
        story.append(Paragraph(clean_text(section.get("heading") or "市场观察"), styles["PortalH1"]))
        thesis = section.get("thesis", "")
        if thesis and not thesis.startswith("本节按主题列出"):
            story.append(ResearchText(clean_text(thesis), styles["PortalLead"]))

        seen = {thesis}
        for key, label in [("consensus", "共同判断"), ("divergences", "分歧与条件差异")]:
            points = [point for point in section.get(key, []) if point not in seen]
            if not points:
                continue
            story.append(Paragraph(label, styles["PortalLabel"]))
            for point in points:
                story.append(ResearchText(clean_text(point), styles["PortalBody"]))
                seen.add(point)

        # Attach exhibits to their first supporting passage, including on cached editions.
        remaining = list(section.get("figure_ids", []))
        for view in section["bank_views"]:
            refs = []
            for source in view.get("sources", []):
                rid = source.get("report_id")
                if rid in reports:
                    pages = page_ranges(source.get("pages") or [])
                    refs.append(f"{rid} 第{pages}页" if pages else rid)
            if not refs:
                refs = [rid for rid in view["report_ids"] if rid in reports]
            byline = clean_text(view["bank"] or "研究摘录")
            if len(view["report_ids"]) == 1:
                report = reports[view["report_ids"][0]]
                subject = re.split(r"[：:｜|]", sanitize_text(report.get("title") or ""))[0].strip()
                if (2 <= len(subject) <= 21 and subject not in (view["bank"], view["view"])
                        and not view["view"].startswith(subject) and not re.match(r"^\d+[-_]", subject)
                        and not subject.lower().endswith(".pdf")):
                    byline += '   <font color="#132F4A">' + clean_text(subject) + '</font>'
            if refs:
                byline += '   <font color="#4D6170" size="8.5">' + clean_text(" · ".join(refs)) + '</font>'
            story.append(Paragraph(byline, styles["PortalLabel"]))
            for index, point in enumerate(view_lines(view)):
                if index and point in seen:
                    continue
                story.append(ResearchText(clean_text(point), styles["PortalSmall" if index else "PortalBody"]))
                seen.add(point)
            matching = [fid for fid in remaining if figures.get(fid, {}).get("report_id") in view["report_ids"]]
            append_figures(matching, 4)
            remaining = [fid for fid in remaining if fid not in matching]
        append_figures(remaining, 4)
        for key, label in [("data_points", "补充数据"), ("catalysts", "催化剂与后续观察")]:
            points = [point for point in section.get(key, []) if point not in seen]
            if points:
                story.append(Paragraph(label, styles["PortalLabel"]))
                for point in points:
                    story.append(ResearchText(clean_text(point), styles["PortalBody"]))
                    seen.add(point)

    for roundup in supporting_roundups:
        story.append(PageBreak())
        title = roundup.get("title") or SOURCE_GROUP_LABELS.get(str(roundup.get("source_group") or ""), "辅助信号")
        story.append(Paragraph(clean_text("辅助信号｜" + str(title)), styles["PortalH1"]))
        if roundup.get("summary"):
            story.append(Paragraph(clean_text(roundup.get("summary")), styles["PortalSmall"]))
        if not roundup.get("themes"):
            story.append(Paragraph("- " + clean_text(roundup.get("summary") or "今日暂无新增报告。"), styles["PortalBody"]))
        for theme in roundup.get("themes") or []:
            block = [Paragraph(clean_text(theme.get("heading") or "辅助研究主题"), styles["PortalH2"])]
            if theme.get("thesis"):
                block.append(Paragraph("<b>" + clean_text(theme.get("thesis")) + "</b>", styles["PortalBody"]))
            story.append(KeepTogether(block))
            for bullet in theme.get("bullets") or []:
                story.append(Paragraph("- " + clean_text(bullet), styles["PortalBody"]))
            append_figures(theme.get("figure_ids") or [], 2)
            story.append(Paragraph(
                clean_text(coverage_sentence(theme.get("references") or [], reports)),
                styles["PortalRef"],
            ))

    if summary.get("closing") and not summary["closing"].startswith(("按上述主题对照", "后续重点是跟踪关键数据能否")):
        story.append(Paragraph("后续观察", styles["PortalH1"]))
        story.append(ResearchText(clean_text(concise(summary.get("closing"), 600)), styles["PortalBody"]))

    story.append(PageBreak())
    story.append(Paragraph("覆盖概览", styles["PortalH1"]))
    story.append(Paragraph(
        clean_text(
            f"今日共纳入 {len(reports)} 篇研究，其中投行/券商 {source_counts['bank_research']} 篇，"
            f"战略咨询 {source_counts['consulting']} 篇，智库/国际机构 {source_counts['institution']} 篇。"
        ),
        styles["PortalBody"],
    ))
    if summary.get("source_kind") == "daily-digest":
        delivery = summary.get("delivery_coverage") or {}
        story.append(Paragraph(clean_text(
            f"选定来源 {daily_total} 份；"
            f"已整理 {delivery.get('included_reports', len(reports))} 份；"
            f"暂缺 {daily_missing} 份。"
            "来源摘要保留原文观点和数字，不将单篇摘录表述为跨机构共识。"
        ), styles["PortalBody"]))
        skipped = [*(summary.get("skipped_reports") or []), *(summary.get("unavailable_originals") or [])]
        if skipped:
            story.append(Paragraph("暂未纳入的来源", styles["PortalH2"]))
            for report in skipped:
                story.append(Paragraph(clean_text(sanitize_text(report.get("source_pdf") or "未命名文件")), styles["PortalSmall"]))
    if summary.get("source_kind") == "ocr-synthesis":
        inventory = summary.get("source_inventory") or {}
        story.append(Paragraph(clean_text(
            f"原始文件 {inventory.get('selected_originals', len(reports))} 份；"
            f"已尝试 {inventory.get('attempted_originals', len(reports))} 份；"
            f"完成整理 {len(reports)} 份；跳过 {inventory.get('skipped_originals', 0)} 份。"
        ), styles["PortalBody"]))
        skipped = summary.get("skipped_reports") or []
        if skipped:
            story.append(Paragraph("跳过文件（单篇处理未完成，已继续其余报告）", styles["PortalH2"]))
            for report in skipped:
                story.append(Paragraph(clean_text(sanitize_text(report.get("source_pdf") or "未命名文件")), styles["PortalSmall"]))
    original_coverage = original_source_coverage_sentence(reports)
    if original_coverage:
        story.append(ResearchText(clean_text(original_coverage), styles["PortalBody"]))
    bank_counts: dict[str, int] = {}
    for report in reports.values():
        if report_source_group(report) != "bank_research":
            continue
        name = report_bank_name(report)
        bank_counts[name] = bank_counts.get(name, 0) + 1
    if bank_counts:
        bank_mix = " / ".join(f"{name} {count}篇" for name, count in sorted(bank_counts.items(), key=lambda item: (-item[1], item[0])))
        story.append(ResearchText(clean_text("投行覆盖：" + bank_mix), styles["PortalBody"]))
    story.append(Paragraph("<b>主题分布</b>", styles["PortalLabel"]))
    for section in bank_roundup.get("sections") or []:
        story.append(Paragraph(
            "- " + clean_text(f"{section.get('heading') or '投行主题'}：{len(section.get('references') or [])} 篇"),
            styles["PortalBody"],
        ))
    if reports:
        story.append(Paragraph("报告来源索引", styles["PortalH2"]))
        for rid, report in reports.items():
            source = report_source_name(report)
            title = concise(sanitize_text(report.get("title") or ""), 100)
            entry = title if title.startswith(source) else f"{source} · {title}"
            story.append(Paragraph(clean_text(f"{rid} · {entry}"), styles["PortalSmall"]))

    story.append(PageBreak())
    story.append(Paragraph("Disclaimer", styles["PortalH1"]))
    for paragraph in DISCLAIMER_TEXT.split("\n\n"):
        story.append(Paragraph(clean_text(paragraph), styles["PortalDisclaimer"]))

    story.append(PageBreak())
    story.append(Spacer(1, 0.8 * cm))
    story.append(Paragraph("扫码查看更多研报", styles["PortalCTA"]))
    cta_image = image_flowable(cta_path, max_width=10.5 * cm, max_height=12.5 * cm)
    if not cta_image:
        raise RuntimeError(f"Could not render required Market Views ending image: {cta_path}")
    story.append(cta_image)

    doc.multiBuild(story)
    if not output_pdf.exists() or output_pdf.stat().st_size < 1024:
        raise RuntimeError(f"PDF was not created or is too small: {output_pdf}")
    import fitz
    with fitz.open(output_pdf) as rendered_pdf:
        page_count = len(rendered_pdf)
        if private_ending:
            verify_ending_image(rendered_pdf, cta_path)
    if page_count > MAX_PAGES:
        if _budget_chars > 1600 and summary.get("synthesis_mode") != "cross-report-v1":
            log(f"PDF has {page_count} pages; compacting module detail while retaining every source reference.")
            return build_pdf(summary_dir, output_pdf, _budget_chars=max(1600, _budget_chars - 1300))
        raise RuntimeError(f"Market Views exceeds the {MAX_PAGES}-page publication limit ({page_count}).")
    missing_figure_ids = sorted(selected_figure_ids.difference(rendered_figure_ids))
    if missing_figure_ids:
        raise RuntimeError(
            "Selected MinerU figures were not rendered into the PDF body: "
            + ", ".join(missing_figure_ids)
        )
    render_stats = {
        "pdf_sha256": hashlib.sha256(output_pdf.read_bytes()).hexdigest(),
        "summary_sha256": hashlib.sha256((summary_dir / "market_views_structured.json").read_bytes()).hexdigest(),
        "figure_candidate_count": len(figures),
        "selected_figure_count": len(selected_figure_ids),
        "rendered_figure_count": len(rendered_figure_ids),
        "rendered_figure_ids": sorted(rendered_figure_ids),
        "pdf_size_bytes": output_pdf.stat().st_size,
        "page_count": page_count,
        "max_pages": MAX_PAGES,
        "module_count": len(bank_roundup.get("sections") or []) + len(supporting_roundups),
        "module_detail_budget": _budget_chars,
    }
    stats_path = summary_dir / "market_views_render_stats.json"
    stats_path.write_text(json.dumps(render_stats, ensure_ascii=False, indent=2), encoding="utf-8")
    log(
        f"Fast PDF generated: {output_pdf} ({output_pdf.stat().st_size} bytes); "
        f"{'OCR reconstructed charts' if summary.get('source_kind') == 'ocr-synthesis' else 'Original-source figures' if summary.get('source_kind') == 'daily-digest' else 'MinerU figures'} "
        f"rendered={len(rendered_figure_ids)}/{len(selected_figure_ids)}"
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--summary-root", default="market_view_summaries")
    parser.add_argument("--date-folder", default="latest")
    args = parser.parse_args()

    root = Path(args.summary_root)
    summary_dir = latest_date_dir(root) if args.date_folder == "latest" else root / args.date_folder
    if not summary_dir.exists():
        raise RuntimeError(f"Summary folder not found: {summary_dir}")
    output_pdf = summary_dir / f"market_views_{summary_dir.name}.pdf"
    build_pdf(summary_dir, output_pdf)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
