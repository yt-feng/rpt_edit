"""Deterministic, source-bounded helpers for public discovery.

No model calls, network access, publication claims, or archive identity changes.
All institution definitions are supplied by the caller's existing entity registry.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from functools import lru_cache
from html import unescape
from html.parser import HTMLParser
import re
import unicodedata
from typing import Any, Iterable
from urllib.parse import urlsplit


def compact(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def site_aliases(origin: str, name: str) -> list[str]:
    """Use only the site's public label and a readable spacing of the same name."""
    hostname = (urlsplit(origin).hostname or "").removeprefix("www.").lower()
    label, _, suffix = hostname.partition(".")
    aliases = [re.sub(r"([a-zA-Z])(?=[\u3400-\u9fff])", r"\1 ", name)]
    if (suffix and not suffix.endswith("invalid") and label not in {"portal", "localhost", "example"}
            and re.fullmatch(r"[a-z][a-z0-9-]{1,34}", label)):
        aliases.insert(0, label)
    return list(dict.fromkeys(alias for alias in aliases if alias and alias != name))


@lru_cache(maxsize=4)
def _institution_prefix_rules(registry: tuple) -> tuple:
    return tuple((re.compile(r"^\s*" + re.escape(alias).replace(r"\ ", r"[\s.]+")
                             + r"(?:研报|研究报告)?(?=$|[\s:：·|｜_\-–—])", re.I), index)
                 for index, (_slug, aliases) in enumerate(registry) for alias in aliases)


@lru_cache(maxsize=65536)
def _institution_prefix_match(value: str, registry: tuple) -> tuple[int | None, int]:
    best_end, best_index = 0, None
    for pattern, index in _institution_prefix_rules(registry):
        match = pattern.match(value)
        if match and match.end() > best_end:
            best_end, best_index = match.end(), index
    return best_index, best_end


def institution_prefix(value: str, definitions: Iterable[dict]) -> tuple[dict | None, int]:
    """Recognize only a leading, delimited source label, never a body mention."""
    definitions = tuple(definitions)
    registry = tuple((row["slug"], tuple(row["aliases"])) for row in definitions)
    index, end = _institution_prefix_match(str(value or ""), registry)
    return (definitions[index] if index is not None else None), end


def repair_institution_prefix(source: str, translated: str, definitions: Iterable[dict]) -> str:
    """Correct a contradictory translated source prefix; preserve all other text."""
    source_bank, _ = institution_prefix(source, definitions)
    translated_bank, end = institution_prefix(translated, definitions)
    if source_bank and translated_bank and source_bank["slug"] != translated_bank["slug"]:
        return str(source_bank["name_zh"]) + translated[end:]
    return translated


def protect_institution_prefix(value: str, identifiers: dict[str, str], definitions: Iterable[dict]) -> str:
    definition, end = institution_prefix(value, definitions)
    if not definition:
        return value
    index = len(identifiers)
    token = f"__KC_PH_{index:04d}__"
    while token in value or token in identifiers:
        index += 1
        token = f"__KC_PH_{index:04d}__"
    identifiers[token] = str(definition["name_zh"])
    return token + value[end:]


def sentence_excerpt(value: str, limit: int = 300) -> str:
    """Keep full short text, or only complete sentences fitting the budget.

    An over-budget single sentence returns empty; callers can use a truthful
    metadata fallback. Never manufacture punctuation after cutting characters.
    """
    text = compact(value)
    if len(text) <= max(0, limit):
        return text
    ends = [match.end() for match in re.finditer(r"[。！？!?][\"'”’）)]*|\.(?=\s|$)", text)]
    candidates = [end for end in ends if end <= limit]
    return text[:max(candidates)].strip() if candidates else ""


class TextBlocks(HTMLParser):
    """Preserve paragraph boundaries while ignoring non-content HTML."""
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.hidden = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "template"}:
            self.hidden += 1
        if tag in {"p", "div", "section", "li", "br", "h1", "h2", "h3", "figcaption"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "template"} and self.hidden:
            self.hidden -= 1
        if tag in {"p", "div", "section", "li", "h1", "h2", "h3", "figcaption"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)


def original_report_names(article: dict[str, Any]) -> list[str]:
    explicit = compact(article.get("source_report_name"))
    parser = TextBlocks()
    parser.feed(str(article.get("content") or ""))
    lines = "".join(parser.parts).splitlines()
    values = [explicit] if explicit else []
    # Explicit metadata is the original basename; the footer is a sanitized
    # presentation alias and must not override that provenance.
    for line in ([] if explicit else lines):
        match = re.search(r"(?:Original\s+report|原始报告|原报告)\s*[：:]\s*(.+)", line, re.I)
        if match:
            value = re.split(r"更新信息参见|查看原文|阅读原文", match.group(1), maxsplit=1)[0]
            values.append(compact(value))
    # Only names, not arbitrary links, private object locators or path traversal.
    return list(dict.fromkeys(value for value in values if value and len(value) <= 600
                             and not re.search(r"(?:https?://|s3://|r2://|\.\./|\\|^[~/])", value, re.I)))


def document_name_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", unescape(str(value or ""))).casefold().strip()
    text = re.sub(r"\.pdf\s*$", "", text)
    # The ingestion pipeline adds a numeric processing prefix. Remove it only
    # when followed by a known institution token; all report dates and financial
    # numbers elsewhere remain part of the exact identity. Collisions still fail
    # closed in ReportSourceIndex.
    text = re.sub(r"^\d{1,4}[-_ ]+(?=(?:gs|jpm|ms|ubs|citi|bofa|db|barc|jef|nom|hsbc|bernstein)(?:[-_ :]|$))", "", text)
    return re.sub(r"[\W_]+", " ", text).strip()


ISSUE_BINDING = "dated-issue-v1"


def _title_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", unescape(value)).casefold()
    return re.sub(r"[\W_]+", " ", text).strip()


def _issuer_labels(definitions: Iterable[dict]) -> tuple:
    registry = defaultdict(set)
    for definition in definitions:
        for alias in definition["aliases"]:
            key = _title_key(alias)
            if key:
                registry[key].add(definition["slug"])
                # Limit the additional full imprint to dated-source matching.
                # This does not expand site-wide topic or headline inference.
                if key == "bofa" and definition["slug"] == "bank-of-america":
                    registry["bofa securities"].add(definition["slug"])
    # Resolve punctuation variants of a leading, explicitly delimited label
    # only. Do not identify the publisher from companies named in the title.
    return tuple(sorted(((key, next(iter(slugs))) for key, slugs in registry.items() if len(slugs) == 1),
                        key=lambda pair: (-len(pair[0]), pair[0])))


def _issue_identity(name: str, registry: tuple, *, intake: bool = False) -> tuple | None:
    text = unicodedata.normalize("NFKC", unescape(name)).strip()
    text = re.sub(r"\.pdf$", "", text, flags=re.I)
    packed = bool(re.match(r"^0[0-9]{3}-[0-9]{2}-", text))
    if intake:
        # One or two packing sequences are permitted on incoming file names.
        # Do not remove calendar years, edition numbers or any internal digits.
        text = re.sub(r"^(?:0[0-9]{3}-)?[0-9]{2}-(?=[^\W\d_])", "", text)
    match = re.fullmatch(r"(.{6,590}?)[\s_–—-]+([0-9]{6})", text)
    if not match:
        return None
    heading, day = match.groups()
    try:
        date(2000 + int(day[:2]), int(day[2:4]), int(day[4:]))
    except ValueError:
        return None
    # Preserve a literal key for a publisher outside the known registry.
    # The issue date and full heading still have to match.
    parts = re.split(r"[-–—:：_]", heading, maxsplit=1)
    token = _title_key(parts[0])
    slug = next((slug for label, slug in registry if label == token), None)
    if len(parts) == 2 and slug:
        rest = parts[1].strip()
        if len(_title_key(rest)) < 5:
            return None
        return (slug, _title_key(rest), day, tuple(re.findall(r"\d+(?:\.\d+)?%?", rest)))
    if len(heading) >= 12 and (not intake or packed):
        return ("", _title_key(heading), day, tuple(re.findall(r"\d+(?:\.\d+)?%?", heading)))
    return None


class ReportSourceIndex:
    """Exact normalized source-name or validated-ID matching, built once.

    Dates and numbers are retained. Only a confirmed archived copy can be
    ignored when one usable copy of the same dated issue remains.
    """
    def __init__(self, items: list[dict[str, Any]], definitions: Iterable[dict] = ()) -> None:
        self.issuers = _issuer_labels(definitions)
        self.by_issue: dict[tuple, set[str]] | None = None
        self.by_id: dict[str, dict[str, Any]] = {}
        self.by_name: dict[str, set[str]] = defaultdict(set)
        self.duplicate_ids: set[str] = set()
        for item in items:
            report_id = str(item.get("id") or "")
            if not report_id:
                continue
            if report_id in self.by_id and item != self.by_id[report_id]:
                self.duplicate_ids.add(report_id)
            self.by_id[report_id] = item
            for field in ("filename", "title"):
                key = document_name_key(str(item.get(field) or ""))
                if key:
                    self.by_name[key].add(report_id)

    def _same_issue(self, value: str) -> set[str]:
        key = _issue_identity(value, self.issuers, intake=True)
        if not key:
            return set()
        if self.by_issue is None:
            self.by_issue = defaultdict(set)
            for rid, item in self.by_id.items():
                for field in ("filename", "title"):
                    identity = _issue_identity(str(item.get(field) or ""), self.issuers)
                    if identity:
                        self.by_issue[identity].add(rid)
        return self.by_issue.get(key, set())

    def _available_issue(self, original, candidates, permitted):
        identity = _issue_identity(original, self.issuers, intake=True)
        if not identity or not identity[0] or not permitted:
            return None
        active = []
        issuers = set()
        for rid in candidates:
            row = self.by_id[rid]
            if not permitted(row):
                return None
            issuers.add(str(row.get("bank_code") or "").strip().casefold())
            if any(_issue_identity(str(row.get(field) or ""), self.issuers) != identity
                   for field in ("filename", "title")):
                return None
            if row.get("available") is True and not row.get("pdf_archived"):
                active.append(row)
            elif not (row.get("available") is False and row.get("pdf_archived") is True):
                return None
        return active[0] if len(active) == 1 and len(issuers) == 1 and "" not in issuers else None

    def resolve(self, article: dict[str, Any], *, permitted=None) -> tuple[str, dict[str, Any] | None]:
        names = original_report_names(article)
        explicit_id = str(article.get("source_report_id") or "")
        if len(names) > 1 and len({document_name_key(name) for name in names}) > 1:
            return "ambiguous", None
        candidates = set().union(*(self.by_name.get(document_name_key(name), set()) for name in names))
        dated = (article.get("source_binding") == ISSUE_BINDING and len(names) == 1
                 and names[0] == article.get("source_report_name"))
        if dated:
            candidates.update(self._same_issue(names[0]))
        if explicit_id:
            if explicit_id in self.duplicate_ids:
                return "ambiguous", None
            if explicit_id not in self.by_id:
                return "unmatched", None
            if names and explicit_id not in candidates:
                return "conflict", None
            return "matched", self.by_id[explicit_id]
        if candidates & self.duplicate_ids:
            return "ambiguous", None
        if len(candidates) > 1:
            active = self._available_issue(names[0], candidates, permitted) if dated else None
            return ("matched", active) if active is not None else ("ambiguous", None)
        if len(candidates) == 1:
            return "matched", self.by_id[next(iter(candidates))]
        return ("unmatched" if names else "not_provided"), None


def title_quality_flags(value: str) -> list[str]:
    title = compact(value)
    flags = []
    if not title:
        flags.append("empty_title")
    if len(title) > 110:
        flags.append("long_title_review")
    if re.search(r"[：:,，、;；\-—]$|(?:以及|分别为|主要包括|如下)$", title):
        flags.append("unfinished_title")
    if re.search(r"(?:此前按|粗略折算|原始输出|作为AI|待补充)", title):
        flags.append("editorial_fragment")
    return flags


# Company and fine-topic labels are controlled retrieval keys, not new page or
# authorship claims. Short ticker symbols require explicit ticker punctuation.
COMPANY_ALIASES: dict[str, tuple[str, ...]] = {
    "micron": ("Micron", "美光"), "nvidia": ("Nvidia", "英伟达"),
    "tsmc": ("TSMC", "Taiwan Semiconductor", "台积电"),
    "smic": ("SMIC", "中芯国际"), "sk-hynix": ("SK Hynix", "海力士"),
    "samsung": ("Samsung", "三星电子"), "microsoft": ("Microsoft", "微软"),
    "amazon": ("Amazon", "亚马逊"), "alphabet": ("Alphabet", "Google", "谷歌"),
    "amd": ("AMD", "超威半导体"), "broadcom": ("Broadcom", "博通"),
    "marvell": ("Marvell", "迈威尔"), "tesla": ("Tesla", "特斯拉"),
    "fedex-freight": ("FedEx Freight", "联邦快递货运"),
    "alibaba": ("Alibaba", "阿里巴巴"), "tencent": ("Tencent", "腾讯"),
    "apple": ("Apple", "苹果公司"), "asml": ("ASML", "阿斯麦"),
    "yutong-bus": ("Yutong Bus", "郑州宇通巴士", "宇通客车"),
    "china-coal-xinji-energy": ("China Coal Xinji Energy", "国投新集", "新集能源"),
    "songcheng-performance": ("Songcheng Performance", "宋城演艺"),
}
TICKERS = {"micron": "MU", "nvidia": "NVDA", "tsmc": "TSM", "smic": "0981.HK",
           "microsoft": "MSFT", "amazon": "AMZN", "alphabet": "GOOGL", "amd": "AMD",
           "broadcom": "AVGO", "marvell": "MRVL", "tesla": "TSLA", "fedex-freight": "FDXF"}


def search_subject(subject: str, original: str, *, issue: bool) -> str:
    """Restore a source-backed name or listing code. Never manufacture a publication date."""
    if issue:
        stamp = re.search(r"\s*[-–—_]\s*((?:0[1-9]|[1-3]\d)\d{4})$", subject)
        if stamp and re.search(r"[-–—_]\s*" + stamp[1] + r"$", original):
            digits = stamp[1]
            try:
                date_value = date(2000 + int(digits[:2]), int(digits[2:4]), int(digits[4:]))
            except ValueError:
                pass
            else:
                subject = subject[:stamp.start()].rstrip() + "（" + date_value.isoformat() + "）"
    if len(subject) > 56 or re.search(r"[（(](?:[A-Z0-9.]{1,12}|[A-Z0-9.]+:[A-Z0-9.]+)[）)]", subject):
        return subject
    matches = []
    for key, labels in COMPANY_ALIASES.items():
        chinese = next((label for label in labels if not label.isascii() and label in subject), "")
        if not chinese:
            continue
        name = next((label for label in labels if label.isascii() and re.search(
            r"(?<![A-Za-z0-9])"+re.escape(label)+r"(?![A-Za-z0-9])", original, re.I)), "")
        if not name or any(label.lower() in subject.lower() for label in labels if label.isascii()):
            continue
        stock = TICKERS.get(key)
        code = stock and re.search(r"(?<![A-Za-z0-9.])" + re.escape(stock) +
                                   r"(?:\.(?:US|HK|TW|O|N))?(?![A-Za-z0-9.])", original)
        value = code[0] if code else name
        if len(value) <= 14 and value.casefold() not in subject.casefold():
            matches.append((chinese, value))
    if len(matches) == 1:
        company, name = matches[0]
        return subject.replace(company, f"{company}（{name}）", 1)
    return subject


_LISTING = re.compile(r"[(（]\s*([A-Z0-9]{1,8}\.(?:US|HK|TW|SZ|SS|SH|T|O|N)|[036]\d{5})\s*[)）]")


def reading_subject(subject: str, source: str) -> str:
    """Use only an explicitly paired, single-company title. Never guess from prose."""
    codes = list(_LISTING.finditer(source))
    if len(codes) != 1 or _LISTING.search(subject) or len(subject) > 47:
        return subject
    code = codes[0]
    if code[1].casefold() in subject.casefold():
        return subject
    company = source[:code.start()].strip(" :：-–—")
    company = re.sub(r"\s+(?:Inc\.?|Corp\.?|Co\.?,?\s+Ltd\.?|Limited|plc)$", "", company, flags=re.I)
    if not re.fullmatch(r"[A-Z][A-Za-z0-9&.' ]{1,28}", company) or re.search(
            r"\b(?:vs|and|outlook|sector|industry|research|preview|review|earnings|survey)\b", company, re.I):
        return subject
    if company.casefold() in subject.casefold():
        return re.sub(re.escape(company), lambda m: m[0] + f"（{code[1]}）", subject, count=1, flags=re.I)
    if len(company) + len(subject) + len(code[1]) > 58:
        return subject
    return f"{company}（{code[1]}）{subject}"


def discovery_title(title: str, original: str, issuer: dict | None, definitions, *, reading=False) -> str:
    """Distinguish an interpretation from the report, respecting visible attribution."""
    prefix, end = institution_prefix(title, definitions)
    if issuer and prefix and issuer["slug"] != prefix["slug"]:
        return title
    institution = issuer or prefix
    subject = title[end:].lstrip(" :：·|｜_-–—") if prefix else title
    source_issuer, source_end = institution_prefix(original, definitions)
    if not institution and not source_issuer:
        # Known bylines without a dedicated hub must appear on both records.
        # A capitalized subject or country code alone cannot identify an issuer.
        label = re.match(r"(BMO|Cantor Fitzgerald)\s*[-–—:：]\s*", original)
        if label and (same := re.match(re.escape(label[1]) + r"\s*[-–—:：]\s*", title)):
            institution = {"name_zh": label[1]}
            source_end = label.end()
            subject = title[same.end():]
    if not subject or not institution:
        return search_subject(title, original, issue=not reading)
    if reading and not prefix and any(word in title[:16] for word in ("研报", "研究报告", "解读")):
        return title
    if prefix and subject.startswith(("研报", "研究报告", "解读")):
        return title
    subject = search_subject(subject, original, issue=not reading)
    if reading and source_end and (not source_issuer or source_issuer["slug"] == institution["slug"]):
        subject = reading_subject(subject, original[source_end:])
    label = "研报解读" if reading else "研报"
    return f"{institution['name_zh']}{label}：{subject}"

FINE_TOPICS = {
    "memory": r"\b(?:memory|dram|nand|hbm)\b|存储器|存储芯片|内存",
    "hbm": r"\bhbm\b|高带宽存储", "dram": r"\bdram\b|动态随机存储",
    "nand": r"\bnand\b|闪存", "cpo": r"\bcpo\b|共封装光学|光电共封装",
    "foundry": r"\bfoundr(?:y|ies)\b|晶圆代工|先进制程",
    "semi-equipment": r"\b(?:lithography|wafer fab equipment)\b|半导体设备|光刻",
    "data-center": r"\b(?:data\s*cent(?:er|re)s?|datacenters?)\b|数据中心|算力中心",
    "robotics": r"\brobot(?:s|ics)?\b|机器人",
    "lng": r"\blng\b|液化天然气", "inflation": r"\b(?:inflation|cpi)\b|通胀|消费者价格",
    "freight": r"\b(?:freight|shipping|logistics)\b|货运|航运|物流",
}


@lru_cache(maxsize=8192)
def research_entities(text: str) -> tuple[frozenset[str], frozenset[str]]:
    companies = set()
    for key, aliases in COMPANY_ALIASES.items():
        for alias in aliases:
            pattern = (r"(?<![A-Za-z0-9])" + re.escape(alias) + r"(?![A-Za-z0-9])") if alias.isascii() else re.escape(alias)
            if re.search(pattern, text, re.I):
                companies.add(key)
                break
        ticker = TICKERS.get(key)
        if ticker and re.search(r"(?:[($（]|\bTicker\s*[:：]\s*)" + re.escape(ticker)
                                + r"(?=[)）\s.]|$)", text):
            companies.add(key)
    fine = {key for key, pattern in FINE_TOPICS.items() if re.search(pattern, text, re.I)}
    return frozenset(companies), frozenset(fine)


def editorial_topic_labels(title: str, digest: str, rules: list) -> list[str]:
    """A title match outranks incidental prose; use digest only as fallback."""
    title_scores, digest_scores = [], []
    for order, (label, pattern) in enumerate(rules):
        title_hits = {match.group(0).casefold() for match in pattern.finditer(title)}
        digest_hits = {match.group(0).casefold() for match in pattern.finditer(digest)}
        if title_hits:
            title_scores.append((len(title_hits), len(digest_hits), -order, label))
        if digest_hits:
            digest_scores.append((len(digest_hits), 0, -order, label))
    scores = sorted(title_scores or digest_scores, reverse=True)
    if not scores:
        return []
    return [row[3] for row in scores[:2] if row[0] >= max(1, scores[0][0] / 2)]


def report_source_metadata(status: Any) -> dict[str, str]:
    """Extract only an original basename from trusted ingestion status.

    Never serialize directories, storage URLs, tokens, or an inferred report ID.
    This sidecar is persisted with the public template, not sent to WeChat.
    """
    if not isinstance(status, dict):
        return {}
    for field in ("source_report_original_name", "original_report_name", "source_pdf"):
        raw = str(status.get(field) or "").strip()
        if not raw or re.search(r"[a-z][a-z0-9+.-]*://|[?\x00-\x1f]", raw, re.I):
            continue
        name = re.split(r"[/\\]", raw)[-1]
        if (name and len(name) <= 600 and name not in {".", ".."}
                and not re.search(r"[<>]", name)):
            return {"source_report_name": name}
    return {}
