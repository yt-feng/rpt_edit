"""Build the reading order from validated daily summaries without provider calls."""
from __future__ import annotations

import json
import re
from pathlib import Path

from market_views_cross_report import (
    balance_plan,
    clean_legacy_excerpt,
    deterministic_plan,
    selected_figures,
)
from market_views_publication_budget import concise


def _excerpt(text: str, limit: int) -> str:
    text = clean_legacy_excerpt(text).strip()
    if len(text) <= limit:
        return text
    stops = [m.end() for m in re.finditer(r"[。！？]|[.!?](?=\s)", text[:limit])]
    return text[:stops[-1]] if stops else concise(text, limit)


def _archived_view(directory: Path, report: dict) -> dict:
    """Use one report and its own page references instead of splicing unrelated sources."""
    rid = report["id"]
    text, evidence = "", []
    path = directory / "ocr_sources" / rid / "summaries.json"
    if re.fullmatch(r"R\d+", rid) and path.is_file():
        for record in json.loads(path.read_text(encoding="utf-8")):
            text = _excerpt(record["summary"], 260)
            if text:
                evidence = [{"report_id": rid, "pages": record["pages"]}]
                break
    return {
        "bank": report.get("institution_name") or "研究摘录",
        "view": text or _excerpt(report.get("digest", ""), 250) or report["title"],
        "report_ids": [rid], "sources": evidence, "data_points": [], "marginal_change": "",
    }


def restore_archived_sections(directory: Path, roundup: dict, reports: dict, figures: dict) -> None:
    """Re-index a wholly unavailable legacy OCR edition from its bound research records."""
    sections = roundup.get("sections") or []
    if not sections or not all("综合模型暂不可用" in row.get("thesis", "") for row in sections):
        return
    inventory = [{"source_pdf": "", **report} for report in reports.values()]
    plan = balance_plan(deterministic_plan(inventory))
    topics = []
    for topic in plan:
        ids = topic["report_ids"]
        topics.append({
            "heading": topic["heading"], "references": ids,
            "bank_views": [_archived_view(directory, reports[rid]) for rid in ids],
            "figure_ids": selected_figures(list(figures.values()), ids),
        })
    roundup["sections"] = topics


def front_page_items(summary: dict, sections: list[dict]) -> list[str]:
    """Lead with attributed research even on a cached or source-only day."""
    highlights = []
    for item in summary.get("executive_summary", []):
        if "综合模型暂不可用" in item or "逐篇落实到机构观点" in item:
            continue
        text = _excerpt(item, 110)
        if text and text not in highlights:
            highlights.append(text)
    if not highlights:
        for section in sections:
            for view in section["bank_views"]:
                text = _excerpt(view["view"], 96)
                if text:
                    highlights.append(f'{view["bank"]}  ·  {text}')
                    break
    return highlights[:4]


def view_lines(view: dict) -> list[str]:
    lines = [view["view"]]
    for item in [*view["data_points"], view["marginal_change"]]:
        if item and all(item.strip("。 ") not in line for line in lines):
            lines.append(item)
    return lines

