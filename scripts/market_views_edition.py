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


# Keep whole sentences so comparisons, signs and conditions stay together.
_METADATA = re.compile(
    r"投行服务|注册做市商|服务客户关系|投行补偿|GS因子|证券相关服务|投资银行服务|"
    r"(?i:unless otherwise noted|modelware|analyst certification|disclosures?|^reported eps|important information)|"
    r"目标价|(?:买入|卖出|增持|减持|中性|持有|跑赢|跑输)[”’」】]?\s*评级|"
    r"与会者包括|财务官|投资者关系|高管名单|(?:联席|首席)执行官|"
    r"薪酬与|分析师.{0,35}(?:认证|隶属)|报告所载观点|个人看法|贡献作者|Reg AC|研究部分析师|"
    r"首选股包括|评级|买入点|^第[0-9]+页|^本报告由|^基准价|"
    r"本报告为|主要介绍|报告封面|分发限制|版权声明|评级分布|评级体系|"
    r"^(?:本页|该页|本表|本图|本段|上页|本节|图表显示|上图|下图|注：)"
)
_SIGNAL = re.compile(r"同比|环比|上升|下降|增长|高于|低于|下调|上调|变化|维持|预期|由于|因为|降至|升至|基点|较上")
_VALUE = re.compile(r"\d(?:\.\d+)?(?:[%％]|亿|万|个基点|美元|元|倍|个百分点|bp\b)")


def _sentences(text: str) -> list[str]:
    text = re.sub(r"(?<=[。；！？]) +", "", text)
    return [s.strip() for s in re.split(r"(?<=[。！？])\s*|(?<=[.!?])\s+(?=[A-Z])", text)
            if s.strip() and not _METADATA.search(s)]


def _salience(sentence: str) -> int:
    return 2 * bool(_VALUE.search(sentence)) + 2 * bool(_SIGNAL.search(sentence)) + int(18 <= len(sentence) <= 110)


def _lead(view: dict) -> str:
    bank = view["bank"]
    choices = _sentences(clean_legacy_excerpt(view["view"]))
    for sentence in choices:
        if re.match(r"^(?:在报告|行业平均|在上述|该公司|其|其中|这|不过|但|此外|与此同时|据此|因此|前者|后者|上述|为此|他|她|它|此前|过去|报告认为|管理层|公司|同时|另外|具体来看)", sentence):
            continue
        if len(sentence) > 105:
            clause, *rest = re.split(r"[；;]", sentence)
            if not rest:
                continue
            sentence = clause.rstrip() + "。"
        if _salience(sentence) >= 3 and len(sentence) <= 105 and not sentence.endswith("…"):
            return sentence if bank in sentence else f"{bank} · {sentence}"
    return ""


# Long reports often end with distribution terms, coverage statistics and
# analyst contacts. Dates and percentages in those notices are not evidence.
_DISCLOSURE = re.compile(
    r"联系(?:方式|电话|信息|人)|电话或邮箱|指定网址|持牌|证券研究牌照|分析师覆盖|"
    r"署名作者|独立研究分析师|投行收入|与报告观点|实益持有|标的发行人|可能持不同|"
    r"证券持仓互不披露|策略师、销售|数据feed|发布时通知|销售与交易|一般性建议|"
    r"分析师(?:及其|薪酬|不得|可能|报酬|持有|判断不定期)|投行客户|覆盖(?:范围名单|中增持)|"
    r"研究覆盖|国别披露|公司特定披露|特定披露|独立分析师|免责声明|监管合规|合规页|"
    r"研究建议|(?:投资|股票|研究|全球)覆盖中|投行关系|投资公司服务|获集团重大服务|"
    r"建议(?:分为|分布|占比|分战术)|固定收益(?:研究|建议)|交易建议|自动平仓|止损水平|"
    r"提交发布|建议可.{0,5}执行|发行人注册|FDIC|受保存款|政府担保仅|策略交易成本|"
    r"授权参与|分销赚取|证券借贷|交易型报酬|适合所有投资者|合格机构投资者|"
    r"销售佣金|投资决策|相反的市场评论|研究观点相反|本报告(?:建议|观点|所述)|"
    r"专有数据库|四舍五入.{0,20}100%|被覆盖公司|与其关联方|及其关联方|全球综合投行|"
    r"信息的完整|不保证完整|书面同意|版权为|禁止将|提示或输入|批量下载|爬虫|抓取器|"
    r"不得(?:使用|将|用于|复制)|未经授权|交易商可能|取得本报告|分配比例|"
    r"(?:买入|增持|中性|持有|卖出|减持)(?:占比|约)?\s*\d+(?:\.\d+)?[%％].{0,64}(?:买入|中性|持有|卖出|减持)|"
    r"证券的进一步信息|术语表|报告日期|不另行通知|不定期发布|客户群体|暂停覆盖|未覆盖（|"
    r"投资者应|自行寻求|独立评估|投资建议|投资顾问|适合接收|财务状况或|直系亲属|"
    r"经纪交易商|金融产品建议|交易员及其他|人工智能工具|提示词|研究产品|法律意见|"
    r"过往表现|未来回报无保证|司法辖区|研究过程|风险披露|信息仅供|批发客户|零售客户|"
    r"许可下|发行人建议|不构成推荐|分发|分销声明|报告首页|报告未经|编制并|研究由|"
    r"私人银行客户|提前撤销|专有财务数据库|交易想法|催化剂观察|为作者在|注册银行|金融工具可得性|"
    r"研究分发|网站查询|^页面|^披露|^页脚|^并定义|^所载信息|^如需|^因四舍五入|^本文件|"
    r"^独立性|^报告提示|^投资者须|^不同司法|^资料来源|^其他情况下|^上述信息|"
    r"FINRA|IBOR|\b(?:disclaimer|redistribution|all rights reserved|compensation|conflicts? of interest)\b|"
    r"(?:\+\d{1,3}|\(\d{2,3}\))[\s-]*\d{3,4}[\s-]*\d{4}\b|https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}",
    re.I)
_EVIDENCE = re.compile(
    r"营收|销量|销售|交付|产能|扩产|投产|订单|新签|库存|需求|供给|短缺|价格|定价|成本|"
    r"净利|盈利|利润|收入|支出|资本开支|现金流|折旧|负债|产量|份额|渗透率|增速|估值|"
    r"税率|关税|进出口|进口|出口|通胀|就业|加息|降息|政策利率|汇率|经济增速|中间价|"
    r"同比|环比|增长|下降|回升|升至|降至|高于|低于|上调|下调|增加|减少|改善|放缓|推迟|"
    r"利率|收益率|市盈率|市净率|市值|溢价|折价|股息|净流入|净流出|回购|股本|"
    r"EPS|EBITDA|GDP|CPI|PPI|(?:sales|demand|margin|revenue|orders|growth|forecast|supply|yield|production|guidance|inflation)\b", re.I)


def _source_finding(text: str) -> bool:
    return (not _DISCLOSURE.search(text)
            and bool(_EVIDENCE.search(text))
            and bool(_VALUE.search(text) or _SIGNAL.search(text) or re.search(
                r"预测|预计|计划|推迟|环比|推动|支撑|驱动|受益|影响|改善|放缓|提速|上调|回落|压缩|扩张|"
                r"上行|下行|带动|增加|减少|导致|依赖|取决于|主要来自|加息|降息|"
                r"rise|fall|expect|increase|decrease|growth|decline|forecast|driven|drives", text, re.I)))


def _source_passages(records: list[dict], excluded: list[str], limit: int, max_paragraphs: int) -> tuple[list[str], list[int]]:
    """Read completed evidence. Keep each sentence tied to its own source pages."""
    from build_market_views_ocr_fallback import boilerplate_only, editorial_norm
    from market_views_source_digest import complete_observation

    candidates = []
    seen = [editorial_norm(v) for v in excluded if v]
    for record in records:
        pages = record.get("pages", [])
        # A source-excerpt summary is a concatenation of the first two rows.
        # The rows themselves carry the more precise single-page citations.
        fields = [] if record.get("method") == "source-excerpt" and record.get("excerpts") else [
            (record["summary"], pages)]
        for key in ("key_points", "differences", "data_points"):
            fields.extend((item, pages) for item in record.get(key, []))
        fields.extend((item["text"], [item["page"]]) for item in record.get("excerpts", []))
        for field, origin in fields:
            if not origin or any(type(page) is not int or page < 1 for page in origin):
                continue
            for sentence in _sentences(reader_text(clean_legacy_excerpt(field))):
                if not 10 <= len(sentence) <= 280 or not complete_observation(sentence):
                    continue
                if not _source_finding(sentence) or boilerplate_only(sentence) or re.search(r"^[-•*]?\s*(?:本块|该块|本分块|上述|如下|接上页)|https?://", sentence):
                    continue
                key = editorial_norm(sentence)
                if re.match(r"^(?:约|近)?[+-]?\d+(?:\.\d+)?[%％].{0,12}[：:]图表", sentence):
                    continue
                if any(key in item or (len(item) >= 22 and item in key) for item in seen):
                    continue
                seen.append(key)
                candidates.append((sentence, origin))

    # Rank on evidence and rotate across distinct page groups before using
    # a second sentence from a page. Keep source order within each paragraph.
    by_pages = {}
    for index, (sentence, origin) in enumerate(candidates):
        by_pages.setdefault(tuple(origin), []).append((index, sentence))
    ranked = []
    for origin, items in by_pages.items():
        items.sort(key=lambda row: -_salience(row[1]))
        for turn, (index, sentence) in enumerate(items):
            ranked.append((turn, -_salience(sentence), index, sentence, origin))
    kept, pages, remaining = [], set(), limit
    for _, _, index, line, origin in sorted(ranked):
        if len(line) > remaining:
            continue
        paragraph = next((items for refs, items in kept
                          if refs == origin and sum(len(s) + 1 for _, s in items) + len(line) <= 280), None)
        if paragraph is None:
            if len(kept) >= max_paragraphs:
                continue
            paragraph = []
            kept.append((origin, paragraph))
        paragraph.append((index, line))
        pages.update(origin)
        remaining -= len(line) + 1
        if remaining < 10:
            break
    return [reader_text(" ".join(line for _, line in sorted(items))) for _, items in kept], sorted(pages)


def _archived_view(directory: Path, report: dict, *, excluded=(), limit: int = 540,
                   max_paragraphs: int = 4) -> dict:
    """Work from the original report only. Never change the signed OCR files."""
    rid = report["id"]
    path = directory / "ocr_sources" / rid / "summaries.json"
    lines, pages = [], []
    if re.fullmatch(r"R\d+", rid) and path.is_file():
        records = json.loads(path.read_text(encoding="utf-8"))
        lines, pages = _source_passages(records, list(excluded), limit, max_paragraphs)
    return {
        "bank": report.get("institution_name") or "研究摘录",
        "view": lines[0] if lines else report.get("title", ""),
        "report_ids": [rid], "sources": [{"report_id": rid, "pages": pages}] if pages else [],
        "data_points": lines[1:], "marginal_change": "",
    }


def _with_report_evidence(directory: Path, section: dict, reports: dict) -> list[dict]:
    """Keep cross-institution comparisons together and attribute additional evidence individually."""
    enriched = []
    used = set()
    for view in section["bank_views"]:
        ids = view["report_ids"]
        # Legacy deterministic views contain the report identifier prefixed
        # to a clipped extract. Prefer intact, separately attributed findings.
        fallback = bool(re.match(r"^R\d+\s+[^：]{1,30}：", view["view"]))
        single = len(ids) == 1 and not fallback
        existing = view_lines(view) if not fallback else []
        excluded = [section.get("thesis"), *existing] if not fallback else []
        available = 540 - sum(map(len, existing)) // max(1, len(ids))
        additions = []
        for rid in ids:
            if rid in used or rid not in reports:
                continue
            detail = _archived_view(directory, reports[rid], excluded=excluded, limit=available,
                                    max_paragraphs=3 - len(view["data_points"]) if single else 4)
            if detail["sources"]:
                additions.append(detail)
                used.add(rid)
        if single and additions:
            detail = additions[0]
            pages = sorted({p for row in view["sources"] + detail["sources"] for p in row["pages"]})
            enriched.append({**view, "sources": [{"report_id": ids[0], "pages": pages}],
                             "data_points": [*view["data_points"], detail["view"], *detail["data_points"]]})
        else:
            if not fallback or len(additions) != len(ids):
                enriched.append(view)
            enriched.extend(additions)
    return enriched


def restore_archived_sections(directory: Path, roundup: dict, reports: dict, figures: dict) -> None:
    """Restore research depth after receipt validation, without another model call."""
    sections = roundup.get("sections") or []
    if not sections:
        return
    legacy = all("综合模型暂不可用" in row.get("thesis", "") for row in sections)
    if legacy:
        inventory = [{"source_pdf": "", **report} for report in reports.values()]
        sections = [{"heading": row["heading"], "references": row["report_ids"],
                     "bank_views": [_archived_view(directory, reports[rid]) for rid in row["report_ids"]]}
                    for row in balance_plan(deterministic_plan(inventory))]
        roundup["sections"] = sections
    eligible = []
    for fig in figures.values():
        spec = fig.get("chart_spec") or {}
        # A single axis cannot compare prices per ounce with prices per
        # tonne. Legacy cards list separate units on separate lines.
        unit = str(spec.get("unit") or "")
        if re.search(r"[\n;；]", unit):
            continue
        if not _METADATA.search(str(fig.get("label") or "")):
            eligible.append(fig)
    for section in sections:
        ids = section["references"]
        if not legacy and (directory / "ocr_sources").is_dir():
            section["bank_views"] = _with_report_evidence(directory, section, reports)
        chosen = section.get("figure_ids", [])
        ordered = sorted(eligible, key=lambda row: row["figure_id"] not in chosen)
        section["figure_ids"] = selected_figures(ordered, ids, limit=4)


# Editorial labels must describe the research, including on old cached issues.
# Keep all of the underlying evidence identifiers and counts in the source JSON.
_PROCESS = re.compile(
    r"跳过文件|未命名文件|暂未纳入|暂缺\s*\d+\s*份|选定来源\s*\d+|已整理\s*\d+\s*[/份]|"
    r"已尝试\s*\d+|原始文件\s*\d+|未完成来源|交付时限|主解析|单篇处理|来源绑定|"
    r"逐篇落实到机构观点|综合模型暂不可用|本模块归纳\s*\d+|该报告仅保留来源覆盖|"
    r"暂无新增报告|没有足够文本|需要纳入本.{0,6}判断的新增|本节按主题列出|"
    r"^(?:本期按|今日以 \d+ 篇|今日纳入\s*\d+|本节综合\s*\d+|按上述主题对照|后续重点是跟踪关键数据能否)|"
    r"\b(?:MinerU|DeepSeek|source_handoff|delivery_coverage|skipped_reports|SHA-?256)\b.{0,30}(?:识别失败|不可用|解析失败|错误|超时|[:：])",
    re.I,
)
_ID = re.compile(r"(?<![A-Za-z0-9])R\d{3,}(?:-C\d+-P\d+)?(?![A-Za-z0-9])")
_FILE_PREFIX = re.compile(
    r"^\d{1,4}[-_](?:(?:GS|MS|JPM|DB|NOM|BofA|Citi|Bernstein|UBS|HSBC|Jefferies|Barclays)[-_])?", re.I)
_FILE_SUFFIX = re.compile(r"(?:[-_]\d{6,8})?(?:\.pdf)?$", re.I)
_NAMES = {"JPM": "摩根大通", "MS": "摩根士丹利", "GS": "高盛", "NOM": "野村",
          "Citi": "花旗", "BofA": "美银", "Bernstein": "伯恩斯坦", "UBS": "瑞银",
          "DB": "德银", "Jefferies": "杰富瑞", "Barclays": "巴克莱", "HSBC": "汇丰"}


def reader_text(value) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if _PROCESS.search(text) or re.search(r"(?i)\.pdf\b", text):
        text = " ".join(s for s in re.split(r"(?<=[。！？])|\n+", text)
                        if not _PROCESS.search(s.strip()) and not re.search(r"(?i)\.pdf\b", s))
    text = re.sub(r"[［\[]R\d{3,} p\.[^\]］]+[\]］]", "", text)
    text = _ID.sub("", text)
    text = re.sub(r"\\([%$&*_\-])", r"\1", text)
    text = re.sub(r"(?<=[。！？；]) +", "", text)
    return re.sub(r"\s+", " ", text).strip(" \t·")


def source_title(value) -> str:
    text = _FILE_PREFIX.sub("", str(value or "").strip())
    text = _FILE_SUFFIX.sub("", text)
    text = re.sub(r"^(?:GS|MS|JPM|NOM|BofA|Citi|Bernstein)[：:]\s*", "", text)
    text = text.replace("_", " ").replace("~", "-")
    return reader_text(text).strip(" -–—|｜")


def source_label(value) -> str:
    text = reader_text(value)
    if _FILE_PREFIX.match(text) or text in {"投行/券商", "来源机构", "未知来源", "投行"}:
        return ""
    return " / ".join(_NAMES.get(part, part) for part in text.split(" / "))


def subject_label(title: str) -> str:
    """A short, literal subject from the report title, never a clipped filename."""
    head = re.split(r"[：:｜|]| [–—] |(?<=）)\s*", title, maxsplit=1)[0].strip()
    company = re.match(r"^(.{2,40}?\b(?:Inc\.|Corp\.|Corporation|Co\.,? Ltd\.?|Limited|plc))(?=\s+|[（(]|$)", head, re.I)
    if company:
        return company.group(1)
    if 2 <= len(head) <= 35:
        return head
    head = re.split(r"[（(]", head, maxsplit=1)[0].strip()
    return head if 2 <= len(head) <= 30 else ""


def _cover_sentence(item: str) -> str:
    text = reader_text(clean_legacy_excerpt(item))
    if not text or _METADATA.search(text):
        return ""
    # English takes more characters for the same reading width. Avoid cutting
    # a sentence between the number and the comparison that explains it.
    limit = 115 if re.search(r"[\u3400-\u9fff]{4}", text) else 270
    if len(text) <= limit and not text.endswith(("…", "...")):
        return text
    stops = [m.end() for m in re.finditer(r"[。！？]|(?<=[a-z0-9%])[.!?](?=\s|$)", text[:limit])]
    return text[:stops[-1]].strip() if stops and stops[-1] > 18 else ""


def front_page_items(summary: dict, sections: list[dict]) -> list[str]:
    """Use a short set of distinct, complete findings. Never pad a sparse day."""
    highlights = []
    for item in summary.get("executive_summary") or []:
        text = _cover_sentence(item)
        if not text:
            continue
        if summary.get("source_excerpt_edition") and not re.search(r"[。！？.!?]$", text):
            continue
        if text not in highlights:
            highlights.append(text)
    if not highlights:
        for section in sections:
            leads = [_cover_sentence(_lead(view)) for view in section["bank_views"]]
            choices = [text for text in leads if text and text not in highlights]
            if choices:
                highlights.append(max(choices, key=_salience))
    if not highlights:
        for section in sections:
            for view in section["bank_views"]:
                text = _cover_sentence(view["view"])
                if text:
                    bank = source_label(view["bank"])
                    entry = f"{bank} · {text}" if bank and bank not in text else text
                    if entry not in highlights:
                        highlights.append(entry)
                    break
    return highlights[:4]


def view_lines(view: dict) -> list[str]:
    lines = []
    for raw in [view["view"], *view["data_points"], view["marginal_change"]]:
        item = reader_text(raw)
        if not item or (lines and item.endswith(("…", "..."))):
            continue
        if all(item.strip("。 ") not in line for line in lines):
            lines.append(item)
    return lines
