#!/usr/bin/env python3
"""Refresh a separate public-safe reading list after completed admin uploads.

Only provenance and availability checks touch admin/hot storage. Editorial inputs
are public metadata and verified published readings. No PDF bodies, upload filenames,
account data or private research text enter the guide. The sole write is OUTPUT.
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import quote, urlsplit

from build_portal_suite_site import (
    TOPIC_HUBS, institution_hub_for_item, item_display_title, item_institution,
    item_published_date, public_source_text, report_seo_path,
)
from portal_discovery_quality import document_name_key, title_quality_flags
from portal_public_readings import readings_from_page
from portal_reading_pairs import add_comparisons, china_equity_reading, specific_topics
from portal_report_visibility import FLOOR_PATH, member_only_report, retired_report_ids, retirement_floor

UPLOADS = "_admin-uploads/v1/items/"
HOT = "_hot-reports/"
OUTPUT = "_discovery/recent-guides/v1.json"
UPLOAD_ID = re.compile(r"(?:[a-f0-9]{8}-[a-f0-9]{4}-[1-8][a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}|upload-[a-f0-9]{32,64})", re.I)
HOT_ID = re.compile(r"hot:[a-f0-9]{16}")
REPORT_ID = re.compile(r"[a-f0-9]{24}")
WINDOW = timedelta(days=28)
HEARTBEAT = timedelta(hours=12)
MAX_ITEMS = 40
TOPICS = {item["slug"] for item in TOPIC_HUBS}


@dataclass(frozen=True)
class Lens:
    topic: str
    match: str
    question: str
    guide: str

    def matches(self, title):
        return bool(re.search(self.match, title, re.I))


# Questions and reproducible comparisons, never claims about unseen conclusions.
# The same narrow expression selects related reading. No report-specific IDs.
LENSES = (
    Lens("tech-ai-semis", r"功率半导体|功率芯片|power semiconductors?",
         "怎样区分功率半导体需求中的出货量和单机用量变化？",
         "按终端用途分组，把设备出货量乘以每台所需的功率器件数量。再对照渠道库存和交货周期，判断订单变化能否反映终端需求。"),
    Lens("tech-ai-semis", r"CoWoS|先进封装|AI\s*封装|advanced packaging|共封装光学|光电共封装",
         "封装技术的进展，怎样换算成可交付的芯片数量？",
         "先分清封装、堆叠与光互连各自解决的问题。比较产能时，核对单位是晶圆、封装件还是成品，再看良率与量产时间。"),
    Lens("macro-fx-rates", r"10\s*[sy年]\s*[-/至与]?\s*30\s*[sy年]",
         "10 年和 30 年期利差变化，来自长端还是短端？",
         "先确认相减顺序，以及比较的是到期收益率还是相对基准的信用利差。选用同币种、同一时点的两端报价，把各端变动换算为基点后再比较。"),
    Lens("tech-ai-semis", r"^(?=.*(?:(?<![a-z])AI(?![a-z])|算力|人工智能))(?=.*(?:资本开支|资本支出|capex|capital spending))",
         "AI 资本开支、可用算力和收入应怎样对照？",
         "把年度投入与多年累计投入分开，依次标出设备交付、产能上线和开始计费的时间。核对算力增幅采用的基期，再检验利用率和单价假设。"),
    Lens("tech-ai-semis", r"数据中心|算力中心|data cent(?:er|re)",
         "数据中心的规划容量与可用容量相差多少？",
         "先核对功率指标指的是园区总供电还是设备负载。再把项目按获批、接电、交付与上架分组，只在同一运营阶段比较利用率。"),
    Lens("equity-strategy", r"^(?=.*(?:股市|股票|股指|A股|港股|equity|stocks?))(?=.*(?:教训|经验|复盘|回顾|lessons|review))",
         "怎样用当时能看到的数据复盘股票策略？",
         "按观点提出的日期排列证据，区分当时公布的数据和事后修订值。选取同期可投资的基准，分开核对行业配置与个股选择的贡献。"),
    Lens("equity-strategy", r"^(?=.*(?:股市|股票|股指|A股|港股|equity|stocks?))(?=.*(?:展望|预测|outlook|forecast))",
         "股市展望中的回报预期，有多少依赖盈利增长？",
         "把指数点位拆成每股盈利与估值倍数，分别固定其中一项，观察另一项需要变化多少。再检查预测期限和股息是否计入回报。"),
    Lens("tech-ai-semis", r"高带宽存储|存储芯片|内存|(?<![a-z])(?:HBM|NAND|DRAM)\d*(?![a-z])",
         "存储芯片供需应按颗数还是按容量比较？",
         "先统一到相同容量单位，再把出货量、单颗容量与单位容量价格拆开看。对照产品代际和客户认证进度，检验不同厂商的供给能否互相替代。"),
    Lens("tech-ai-semis", r"晶圆代工|先进制程|foundr(?:y|ies)|台积电|TSMC",
         "晶圆代工扩产何时能转化为收入？",
         "以制程节点区分产线，把计划装机、客户验证和量产排到同一条时间线上。核对利用率与良率，避免直接把名义产能当作出货量。"),
    Lens("autos-ev-batteries", r"新能源汽车|电动汽车|电动车|electric vehicles?",
         "电动车销量变化能否由终端需求解释？",
         "在同一市场对齐批发、零售和上牌数据，单列出口与渠道库存。比较新旧车型的成交价和促销周期，观察销量变化是否集中在换代窗口。"),
    Lens("autos-ev-batteries", r"动力电池|锂电池|锂电产业|EV batter",
         "电池出货量和装车量为什么会不同步？",
         "统一电量单位，分列乘用车、商用车和储能用途。再把出货与装车时间错开一个交付周期，检查出口与库存能否解释差额。"),
    Lens("macro-fx-rates", r"通胀|消费者价格|inflation|(?<![a-z])CPI(?![a-z])",
         "通胀变化有多少来自基数效应？",
         "对照同一篮子的同比和经季调环比，再按权重拆分住房、能源与服务价格。检查上年同期的异常值是否正在退出计算窗口。"),
    Lens("macro-fx-rates", r"美联储|联邦基金利率|FOMC|Federal Reserve",
         "如何区分政策利率预期和市场已经计入的变化？",
         "先固定观察日期，逐次会议排列政策路径，再与同一时点的利率期货对照。区分单次调整、全年累计变化与年末利率水平。"),
    Lens("internet-media", r"微短剧|短剧行业|短剧市场|mini[ -]drama|short[ -]form drama",
         "短剧增长来自新增观众还是付费变化？",
         "按投放渠道对齐新增用户、留存和付费周期，分开记录广告与用户付费收入。比较不同平台时先核对分成前后口径。"),
    Lens("industrials-capex", r"人形机器人|工业机器人|humanoid|industrial robots?",
         "机器人订单距可重复交付还有哪些环节？",
         "区分意向、签约、交付和验收，按场景核对有效作业时间与人工干预频次。用每小时作业成本比较方案，单列维护与部署费用。"),
    Lens("energy-utilities", r"原油|油价|crude oil|oil prices?",
         "原油供需变化能否在库存中得到印证？",
         "把日均产量、进口与炼厂加工量换算到同一统计周期，对照商业库存变化。核对储备投放和运输在途量，避免混用不同地区的价格基准。"),
    Lens("banks-financials", r"银行业|净息差|商业银行|net interest margin|banking sector",
         "怎样拆解银行净息差的变化？",
         "将贷款重定价、存款到期和资金来源变化分别列出，比较资产收益率与负债成本的调整时间。核对年化方法和平均余额口径。"),
    Lens("real-estate", r"房地产|住宅市场|房价|housing market|home prices",
         "楼市成交变化来自价格、成交面积还是城市结构？",
         "把新房和二手房分开，按相同城市样本比较成交面积与均价。核对网签、认购和回款的时间差，再判断成交变化能否反映现金流。"),
)


def reading(lens, title):
    """Focus a question on public title terms, never on predicted outcomes."""
    if not lens:
        return "", ""
    if re.search("CPU", title, re.I) and "功率半导体" in title:
        return ("CPU 出货量和单机配置，分别会怎样影响功率半导体需求？",
                "先按服务器和个人电脑区分终端，再核对每台设备的 CPU 数量与供电方案。用出货量乘以单机功率器件用量，最后对照库存与交付周期。")
    if all(token in title.casefold() for token in ("cowos", "cpo", "wow")):
        return ("CoWoS、CPO 和 WoW 分别解决芯片集成的哪一步？",
                "画出芯片、存储和光互连之间的数据路径，标出每项技术改变的连接位置。对照带宽、功耗和良率时，先核对测试条件，再区分样片和量产。")
    if lens.topic == "equity-strategy":
        year = re.search(r"(?<!\d)(20\d{2})\s*年", title)
        if year and re.search("复盘|回顾|教训|经验", title):
            return f"复盘 {year[1]} 年的股票策略，哪些判断能用当时的数据检验？", lens.guide
        if year and re.search("中国股市|中国股票", title) and "展望" in title:
            return f"{year[1]} 年中国股市展望中，盈利与估值分别如何影响回报？", lens.guide
    if lens.topic == "tech-ai-semis" and re.search(r"AI|人工智能", title, re.I) and re.search(r"资本开支|资本支出|capex", title, re.I):
        horizon = re.search(r"(?:到|至|截至)\s*(20\d{2})\s*年", title)
        if horizon:
            return f"到 {horizon[1]} 年，AI 资本开支、算力和收入如何按同一时间轴比较？", lens.guide
    if "美元" in title and "新兴市场" in title and lens.topic == "macro-fx-rates" and "30" in title and "10" in title:
        return "新兴市场美元债的 10 年与 30 年期利差变化，来自哪一端？", lens.guide
    return lens.question, lens.guide


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except ValueError:
        return None


def iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


UNSAFE_TEXT = re.compile(
    r"[<>@\\\x00-\x1f]|://|www\.|jefferies|富瑞|\bjef\b|(?:token|signature|key|password)="
    r"|\b[a-f0-9]{24,}\b|(?<!\d)1[3-9]\d{9}(?!\d)", re.I,
)


def clean(value):
    if not isinstance(value, str) or UNSAFE_TEXT.search(value):
        return ""
    text = public_source_text(value)
    return "" if UNSAFE_TEXT.search(text) else text


def good_title(value):
    title = re.sub(r"\.pdf$", "", clean(value), flags=re.I).strip()
    if (not 10 <= len(re.sub(r"[\W_]+", "", title)) <= 160 or len(title) > 160
            or set(title_quality_flags(title)) - {"long_title_review"}
            or re.search(r"^(?:tmp|temp|test|scan|document|untitled|download|临时|测试|未命名|近期热门报告|扫描件|新建文档|副本)(?![a-z])|\.pdf|\.tmp|\.part|\.docx|\.zip|[_]{2,}", title, re.I)
            or len(re.findall(r"[a-z\u3400-\u9fff]", title, re.I)) < 6):
        return ""
    return title


@dataclass(frozen=True)
class Event:
    added: datetime
    upload: str
    hot: str
    report: str


def completed(row, upload_id, now):
    if (not UPLOAD_ID.fullmatch(upload_id) or row.get("version") != 1
            or row.get("status") != "completed" or row.get("upload_id") != upload_id):
        return None
    added = timestamp(row.get("completed_at"))
    if not added or not now - WINDOW < added <= now:
        return None
    result = row.get("result")
    target = row.get("target_id")
    if not isinstance(result, dict) or not isinstance(result.get("item"), dict):
        return None
    if not isinstance(target, str) or result["item"].get("id") != target:
        return None
    if (row.get("kind"), row.get("target_source")) == ("hot-report", "hot") and HOT_ID.fullmatch(target):
        return Event(added, upload_id, target, "")
    if ((row.get("kind"), row.get("target_source"), result.get("repair_kind")) == ("catalog-report", "catalog", "text_only")
            and row.get("repair_kind", "text_only") == "text_only" and REPORT_ID.fullmatch(target)):
        item = result.get("hot_report")
        hot = item.get("id") if isinstance(item, dict) else None
        if isinstance(hot, str) and HOT_ID.fullmatch(hot):
            return Event(added, upload_id, hot, target)
    return None


def eligible(event, metadata, public, head):
    # Archived hot copies may expire long before 28 days. Repairs can then
    # reference only the still-indexable original, never the removed copy.
    if metadata is None:
        return bool(event.report)
    reason = "text_only_upload" if event.report else "manual_upload"
    if (metadata.get("id") != event.hot or metadata.get("source") != "hot"
            or metadata.get("origin_report_id") != (event.report or event.hot)
            or metadata.get("origin_source") != ("catalog" if event.report else "manual")
            or not isinstance(metadata.get("archive_reasons"), list)
            or reason not in metadata["archive_reasons"] or member_only_report(metadata)):
        return False
    if event.report:
        # A deleted hot PDF is not the deletion of the public catalog page.
        # Nothing here points to that PDF or implies the file is still available.
        return metadata.get("retention_state") in ("active", "deleted")
    if (metadata.get("retention_state") != "active" or metadata.get("upload_id") != event.upload
            or not public or public.get("id") != event.hot or public.get("source") != "hot" or member_only_report(public)
            or any(public_source_text(metadata.get(k)) != public_source_text(public.get(k))
                   for k in ("title_cn", "title", "institution"))):
        return False
    pdf = head(HOT + "pdfs/" + event.hot[4:] + ".pdf") or {}
    binding = pdf.get("Metadata", {})
    return (binding.get("upload_id") == event.upload and binding.get("report_id") == event.hot
            and pdf.get("ContentLength", 0) > 0 and pdf["ContentLength"] == metadata.get("size_bytes"))


def editions(row):
    return {key for field in ("title", "title_zh", "title_cn")
            if (key := document_name_key(row.get(field))) and len(key) >= 10}


def public_path(rid):
    return "/" + report_seo_path(rid)


def suggestions(catalog, lens, names, rid, live, title):
    # A Chinese market outlook may pair with a Chinese market review.
    # The word "outlook" alone must not pair unrelated countries.
    matches_topic = china_equity_reading if lens.topic == "equity-strategy" and china_equity_reading(title) else lens.matches
    matches, seen = [], set(names)
    for row in catalog:
        if row["id"] == rid or not (matches_topic(row.get("title_zh") or "") or matches_topic(row.get("title") or "")):
            continue
        candidate = good_title(item_display_title(row))
        keys = editions(row)
        if not keys or seen & keys or not candidate or not matches_topic(candidate):
            continue
        seen.update(keys)
        if live(row["id"]):
            matches.append({"title": candidate, "path": public_path(row["id"])})
        if len(matches) == 2 or len(seen) > 16:
            break
    return matches


def generate(events, catalog, public_hot, read, head, live, floor):
    blocked = retired_report_ids(catalog) | floor
    public = {r["id"]: r for r in catalog["items"]
              if REPORT_ID.fullmatch(r.get("id", "")) and r["id"] not in blocked
              and (r.get("title") or r.get("title_zh"))}
    # Collection date is a ranking fallback only, never a publication date.
    ordered = sorted(public.values(), key=lambda r: (item_published_date(r) or str(r.get("date_folder", "")), r["id"]),
                     reverse=True)
    # Resolve only exact, unambiguous titles, retaining dates and edition numbers.
    wanted = set().union(*(editions(public_hot.get(e.hot, {})) for e in events if not e.report))
    lookup = {k: set() for k in wanted}
    if wanted:
        for row in catalog["items"]:
            for name in wanted & editions(row):
                lookup[name].add(row["id"])
    seen, output = set(), []
    for event in sorted(events, key=lambda e: (e.added, e.hot), reverse=True):
        manual = public_hot.get(event.hot)
        if event.hot in seen or (not event.report and not manual):
            continue
        metadata = read(HOT + "items/" + event.hot[4:] + ".json")
        if not eligible(event, metadata, manual, head):
            continue
        rid = event.report
        if not rid:
            ids = set().union(*(lookup[k] for k in editions(manual)))
            if len(ids) > 1:
                continue
            rid = next(iter(ids), "")
        if rid:
            row = public.get(rid)
            if not row or rid in seen:
                continue
            title = good_title(item_display_title(row))
        else:
            row = {"bank_name": manual.get("institution"), "title": manual.get("title"), "title_cn": manual.get("title_cn")}
            title = good_title(row["title_cn"]) or good_title(row["title"])
        names = editions(row)
        lens = next((l for l in LENSES if l.matches(title)), None)
        # Never invent a reading angle for an unknown topic. A verified report
        # can still be listed by title. Hot-only items stay on their original list.
        if not title or not names or seen & names or (not lens and not rid) or (rid and not live(rid)):
            continue
        question, guide = reading(lens, title)
        institution = clean(item_institution(row))
        hub = institution_hub_for_item(row) or {}
        output.append({
            "id": event.hot, "report_id": rid, "title": title,
            "institution": institution if institution != "研究机构" and len(institution) <= 100 else "",
            "institution_slug": hub.get("slug", ""), "topic_slug": lens.topic if lens and lens.topic in TOPICS else "",
            "added_at": iso(event.added), "published_date": item_published_date(row),
            "path": public_path(rid) if rid else "/doc.html?id=" + quote(event.hot, safe=""),
            "question": question, "guide": guide,
            "related": suggestions(ordered, lens, names, rid, live, title) if lens else [],
        })
        seen.update(names | {event.hot, rid})
        if len(output) >= MAX_ITEMS:
            break
    return output


class ReportPage(HTMLParser):
    """Accept only the exact live canonical, not a soft 404 or sign-in page."""

    def __init__(self):
        super().__init__()
        self.canonicals = []
        self.report_ids = []
        self.robots = []
        self.alternate = ""
        self._heading = False
        self._next = False
        self._reading = False

    def handle_data(self, text):
        if self._heading:
            self._next = text.strip() == "英文标题"
        if self._reading:
            self.alternate += text

    def handle_endtag(self, tag):
        if tag == "h2":
            self._heading = False
        if tag == "p":
            self._reading = False

    def handle_starttag(self, tag, attrs):
        if tag == "h2":
            self._heading, self._next = True, False
        if tag == "p":
            self._reading, self._next = self._next, False
        attrs = dict(attrs)
        if tag == "link" and attrs.get("rel") == "canonical":
            self.canonicals.append(attrs.get("href"))
        if tag == "body" and attrs.get("data-page") == "seo-report" and attrs.get("data-source") == "catalog":
            self.report_ids.append(attrs.get("data-report-id"))
        if tag == "meta" and attrs.get("name") in ("robots", "googlebot", "bingbot"):
            self.robots.append(attrs.get("content") or "")

    def valid(self, rid, canonical, header):
        directives = (",".join(self.robots + [header])).lower()
        return (self.canonicals == [canonical] and self.report_ids == [rid]
                and not re.search(r"\b(noindex|none)\b", directives))


class PublicSite:
    def __init__(self, origin):
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry

        self.origin = origin.rstrip("/")
        parsed = urlsplit(self.origin)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.path or parsed.query or parsed.fragment:
            raise ValueError("Invalid public origin")
        self.site = requests.Session()
        self.site.mount("https://", HTTPAdapter(max_retries=Retry(
            total=2, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods={"GET"}, respect_retry_after_header=False,
        )))
        self.pages = {}
        self.reading_pages = {}
        self.originals = {}

    def get(self, path):
        return self.site.get(self.origin + path, timeout=(5, 35), allow_redirects=False)

    def catalog(self):
        response = self.get("/data/catalog.json")
        if response.status_code != 200:
            raise ValueError("Catalog unavailable")
        data = response.json()
        if not isinstance(data.get("items"), list) or not data["items"]:
            raise ValueError("Missing catalog")
        if data.get("item_count", len(data["items"])) != len(data["items"]):
            raise ValueError("Incomplete catalog")
        if not any(REPORT_ID.fullmatch(r.get("id", "")) for r in data["items"]):
            raise ValueError("Unknown catalog schema")
        return data

    def live(self, rid):
        if rid not in self.pages:
            path = public_path(rid)
            response = self.get(path)
            if response.status_code not in (200, 301, 302, 307, 308, 403, 404, 410):
                raise ValueError("Report check unavailable")
            page = ReportPage()
            if response.status_code == 200 and "text/html" in response.headers.get("Content-Type", ""):
                page.feed(response.content.decode("utf-8"))
            self.pages[rid] = page.valid(rid, self.origin + path, response.headers.get("X-Robots-Tag", ""))
            if self.pages[rid] and page.alternate:
                alternate = good_title(page.alternate.strip())
                if alternate and re.search(r"[a-z]{4,}", alternate, re.I):
                    self.originals[path] = alternate
            if (self.pages[rid] and b'"subjectOf"' in response.content and len(response.content) <= 524288
                    and not re.search(r"nosnippet|nofollow|noarchive|max-snippet:\s*0", response.headers.get("X-Robots-Tag", ""), re.I)):
                self.reading_pages[rid] = response.content
        return self.pages[rid]

    def add_readings(self, rows, subjects=None):
        add_comparisons(rows, self.originals, subjects)
        # Use exactly the English heading already visible on the published page.
        # Limit it to focused bilingual research questions, never filenames.
        for row in rows:
            original = self.originals.get(row["path"], "")
            if (original and re.search(r"[一-鿿]", row["title"]) and not re.search(r"[一-鿿]", original)
                    and original not in row["title"] and specific_topics(original)):
                both = row["title"] + " · " + original
                if len(both.encode("utf-16-le")) <= 320 and good_title(both):
                    row["title"] = both
        # Only primary cards are eligible, never a similar title or a hot-only upload.
        for row in rows:
            rid = row.get("report_id", row["id"])
            content = self.reading_pages.get(rid)
            if content and row["path"] == public_path(rid):
                article = readings_from_page(content, self.origin, rid, lambda path: PublicSite(self.origin).get(path))
                if article:
                    row["reading"] = article


class IndexRepairPending(ValueError):
    """The public list and its storage generation have not converged yet."""


class Storage:
    def __init__(self):
        import boto3
        from botocore.config import Config

        self.bucket = os.environ["R2_BUCKET"]
        self.client = boto3.client(
            "s3", region_name="auto",
            endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
            aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
            config=Config(signature_version="s3v4", retries={"max_attempts": 4, "mode": "standard"},
                          request_checksum_calculation="when_required", response_checksum_validation="when_required"),
        )

    def optional(self, operation, key):
        from botocore.exceptions import ClientError

        try:
            return operation(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("NoSuchKey", "NotFound", "404"):
                return None
            raise

    def head(self, key):
        return self.optional(self.client.head_object, key)

    def document(self, key):
        if not key.endswith(".json"):
            raise ValueError("Only metadata is readable")
        obj = self.optional(self.client.get_object, key)
        if not obj:
            return None, None
        if obj["ContentLength"] > 8 * 1024 * 1024:
            raise ValueError("Unexpected metadata size")
        value = json.loads(obj["Body"].read())
        if not isinstance(value, dict):
            raise ValueError("Unexpected metadata type")
        return value, obj["ETag"]

    def read(self, key):
        return self.document(key)[0]

    def events(self, now):
        for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=UPLOADS):
            for listing in page.get("Contents", []):
                key = listing["Key"]
                if not key.endswith(".json") or listing["LastModified"] < now - WINDOW:
                    continue
                uid = key[len(UPLOADS):-5]
                if UPLOAD_ID.fullmatch(uid):
                    event = completed(self.read(key) or {}, uid, now)
                    if event:
                        yield event

    def public_hot(self):
        index = self.read(HOT + "indexes/public-v2.json")
        if not index or index.get("version") != 2 or not isinstance(index.get("items"), list):
            raise ValueError("Hot index unavailable")
        stale = self.head(HOT + "indexes/public-v2-stale.json")
        marker = ""
        if stale:
            generation = stale.get("Metadata", {}).get("generation", "")
            marker = "generation:" + generation if generation else "etag:" + stale["ETag"].strip('"')
        if marker != index.get("stale_marker", ""):
            raise IndexRepairPending("Awaiting public index repair")
        items = [r for r in index["items"] if not member_only_report(r)]
        return {r["id"]: r for r in items[:500]}

    def put(self, value, etag):
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        self.client.put_object(
            Bucket=self.bucket, Key=OUTPUT, Body=json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(),
            CacheControl="private, no-store", ContentType="application/json; charset=utf-8", **condition,
        )
        if self.read(OUTPUT) != value:
            raise ValueError("Output verification failed")


def current_hot(storage, site, check_only):
    try:
        return storage.public_hot()
    except IndexRepairPending:
        if check_only:
            raise
    # A normal, small list read asks the existing handler to repair a stale
    # generation in the background. Never use that response as source data.
    response = site.get("/api/hot-reports?limit=1")
    if response.status_code not in (200, 503):
        raise ValueError("Public list unavailable")
    for delay in (2, 4, 8, 16, 30):
        time.sleep(delay)
        try:
            return storage.public_hot()
        except IndexRepairPending:
            continue
    # Do not write, touch the last successful timestamp or issue notifications.
    raise IndexRepairPending("Public index repair did not finish in time")


def refresh(storage, site, now, check_only=False):
    previous, etag = storage.document(OUTPUT)
    events = list(storage.events(now))
    rows = []
    if events:
        hot = current_hot(storage, site, check_only) if any(not e.report for e in events) else {}
        rows = generate(events, site.catalog(), hot, storage.read, storage.head, site.live, retirement_floor(FLOOR_PATH))
    site.add_readings(rows)
    previous = previous or {}
    generated = timestamp(previous.get("generated_at"))
    changed = previous.get("version") != 1 or previous.get("items") != rows
    if not check_only and (changed or not generated or not now - HEARTBEAT < generated <= now):
        storage.put({"version": 1, "generated_at": iso(now), "items": rows}, etag)
    return {"changed": str(changed).lower(), "active_count": len(rows), "reading_count": sum("reading" in row for row in rows),
            "comparison_count": sum("comparison" in row for row in rows),
            "recent_count": sum(timestamp(r["added_at"]) > now - timedelta(hours=72) for r in rows)}


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="read only, aggregate counts only")
    args = parser.parse_args()
    try:
        status = refresh(Storage(), PublicSite(os.environ["PORTAL_SITE_URL"]), datetime.now(timezone.utc), args.check)
        print(json.dumps(status))
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
                for key, value in status.items():
                    print(f"{key}={value}", file=fh)
    except Exception as exc:
        # SDK and HTTP exception details may include bucket paths, headers or URLs.
        # Include only function names and line numbers from this script.
        trace = exc.__traceback__
        frames = []
        while trace:
            code = trace.tb_frame.f_code
            if code.co_filename == __file__:
                frames.append(f"{code.co_name}@{trace.tb_lineno}")
            trace = trace.tb_next
        print(f"Recent guide refresh failed ({type(exc).__name__}, {'/'.join(frames)}). Retry on next run.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
