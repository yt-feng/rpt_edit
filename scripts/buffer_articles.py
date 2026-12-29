"""Select Chinese WeChat articles from the approved public archive for Buffer."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlsplit

from build_portal_suite_site import (
    SEO_INDUSTRY_RULES, blog_title_core, validate_blog_archive_record,
)
from fetch_release_asset import fetch_release_asset
from institution_names import INSTITUTION_PATTERNS, canonical_institution_name
from portal_discovery_quality import (
    TextBlocks, compact, document_name_key, editorial_topic_labels, institution_prefix, title_quality_flags,
)
from portal_home_landing import INSTITUTION_HUBS
from portal_report_visibility import member_only_report
from watch_recovered_article_publication import record_expectation, verify_live
from wechat_jefferies import draft_article_reason

ARCHIVE = Path(__file__).resolve().parents[1] / "portal_suite/data/blog_archive"
ORIGIN = "https://kcdesk.com"
BRAND = urlsplit(ORIGIN).hostname.split(".", 1)[0]
INSTITUTIONS = frozenset(name for _, name in INSTITUTION_PATTERNS)
# Only this published revision mixes incremental subscriptions with net surplus.
# A corrected body has a new fingerprint and can be selected normally.
REVIEW_SLUGS = frozenset({"20261216-9308eeaa4d0f0809"})
# The producers commit these sources after successful draft submission and readback.
SOURCES = {"xhs_notes", "institutions", "consulting", "ark", "institutions_bis_repair", "root"}
HAN = re.compile(r"[\u3400-\u9fff]")
END = re.compile(r'[。！？!?][”’」』）"\]]*')
FOOTER = re.compile(r"^(?:欢迎扫码|扫码|撰稿|责编|排版|本期研报|更新信息参见|Original report|.*免责声明)", re.I)
EXCLUDE = re.compile(
    r"https?://|www\.|\b\w+\.(?:com|pdf|invalid)\b|@|\u200b|\ufffd|…|\.{3}|"
    r"知识星球|公众号|点击阅读|扫码|加入会员|正文暂不可用|未命名文章|待补充|"
    r"KC桌面|KC评论|编辑评论|原文译摘|如[下上]图|见图\s*\d|^图\s*\d",
    re.I,
)


def _chinese(value: str) -> bool:
    # Keep technical proper nouns and economic figures, but no parallel English copy.
    count = len(HAN.findall(value))
    return count >= 6 and count * 3 >= len(value) and not EXCLUDE.search(value)


def _weight(value: str) -> int:
    # X's single-weight ranges. Counting multi-codepoint emoji individually is conservative.
    return sum(1 if ord(c) <= 4351 or 8192 <= ord(c) <= 8205 or 8208 <= ord(c) <= 8223
               or 8242 <= ord(c) <= 8247 else 2 for c in value)


def _twitter_copy_weight(value: str) -> int:
    # X also recognizes bare domains inside the copy, including stock symbols
    # such as 603986.SS and TWST.US. Reserve at least 23 for each possible
    # match without shortening ordinary text or treating decimals as links.
    domains = re.finditer(r"(?<![a-z0-9-])(?:[a-z0-9-]+\.)+[a-z]{2,}", value, re.I | re.ASCII)
    return _weight(value) + sum(max(0, 23 - len(m[0])) for m in domains)


def _excerpt(value: str, available: int, measure=len) -> str:
    """Keep only a contiguous run of complete sentences, with paired quotation marks."""
    best = ""
    for match in END.finditer(value):
        prefix = value[:match.end()]
        if measure(prefix) > available:
            break
        if all(prefix.count(left) == prefix.count(right) for left, right in
               (("“", "”"), ("（", "）"), ("「", "」"), ("《", "》"))):
            best = prefix
    return best


@lru_cache(maxsize=512)
def _issuer(label: str) -> str:
    """Resolve only a complete source label. A company in the story is not its author."""
    name = canonical_institution_name(re.sub(r"(?:研究报告|研报解读|研报)$", "", label.strip()))
    if name in INSTITUTIONS:
        return name
    bank, end = institution_prefix(name, INSTITUTION_HUBS)
    if bank and end == len(name):
        return bank["name_zh"]
    return next((zh for pattern, zh in INSTITUTION_PATTERNS if pattern.fullmatch(name)), "")


@lru_cache(maxsize=2048)
def _byline(title: str) -> tuple[str, str]:
    parts = re.split(r"[：:]", title, maxsplit=1)
    if len(parts) == 2 and parts[1].strip():
        name = _issuer(parts[0])
        if name:
            return name, parts[1].strip()
    return "", title


def social_headline(title: str) -> str:
    issuer, topic = _byline(title)
    return f"{issuer}研报解读｜{topic}" if issuer else title


@dataclass(frozen=True)
class Article:
    slug: str
    fingerprint: str
    title: str
    paragraphs: list[str]
    report_key: str = ""
    _expectation: dict = field(default_factory=dict, repr=False, compare=False)

    related_slugs: tuple[str, ...] = field(default=(), compare=False)
    related_titles: tuple[str, ...] = field(default=(), compare=False)
    issuer_conflict: bool = False

    @property
    def url(self) -> str:
        return f"{ORIGIN}/blog/{self.slug}.html"

    def twitter_lead(self) -> str:
        remaining = 280 - 23 - _weight(self.title + "\n\n\n\n")
        return _excerpt(self.paragraphs[0], remaining, _weight)

    @property
    def video_title(self) -> str:
        issuer, topic = _byline(self.title)
        return f"{topic}｜{issuer}研报解读 · {BRAND}"

    def needs_review(self) -> bool:
        # The isolated first sentence must not put an analyst's or an executive's
        # first-person forecast in the publisher's voice.
        opener = END.split(self.paragraphs[0], maxsplit=1)[0]
        return (self.issuer_conflict or self.slug in REVIEW_SLUGS
                or "我们" in self.title or "我们" in opener)

    def twitter_copy(self, *, label: str = BRAND) -> str:
        # Account for the article URL separately. If the full headline crowds
        # out the evidence, use a complete opening sentence with the byline.
        heading = social_headline(self.title)
        issuer, _ = _byline(self.title)
        credit = label if issuer else f"{label} · 研报解读"
        remaining = 280 - 23 - _twitter_copy_weight(f"{heading}\n\n\n\n{credit} ")
        lead = _excerpt(self.paragraphs[0], remaining, _twitter_copy_weight)
        if len(lead) >= 20:
            return f"{heading}\n\n{lead}\n\n{credit} "
        credit = f"{label} · {issuer}研报解读"
        lead = _excerpt(self.paragraphs[0], 280 - 23 - _twitter_copy_weight(f"\n\n{credit} "), _twitter_copy_weight)
        return f"{lead}\n\n{credit} " if len(lead) >= 20 else ""

    def text(self, service: str, *, label: str = BRAND) -> str:
        if self.needs_review():
            raise ValueError("Buffer copy requires editorial review")
        if service not in {"twitter", "linkedin", "youtube"}:
            raise ValueError("Unsupported Buffer service")
        link = self.url if service == "youtube" else (
            f"{self.url}?utm_source={service}&utm_medium=social&utm_campaign=buffer"
        )
        if service == "twitter":
            copy = self.twitter_copy(label=label)
            if not copy:
                raise ValueError("No full sentence fits the X budget")
            return copy + link
        # Prefer the original complete opening paragraphs over the short WeChat
        # digest, which often appends a fragment or repeats the shortened headline.
        limit, count = (520, 3) if service == "linkedin" else (310, 2)
        issuer, _ = _byline(self.title)
        blocks = [social_headline(self.title)] if service == "linkedin" else []
        for paragraph in self.paragraphs[:count]:
            excerpt = _excerpt(paragraph, limit)
            if excerpt:
                blocks.append(excerpt)
            if excerpt != paragraph:
                break
            limit -= len(excerpt)
        if service == "youtube":
            blocks.append(f"{label} · {issuer}研报解读\n{link}")
        else:
            credit = label if issuer else f"{label} · 研报解读"
            blocks.append(f"{credit} · 阅读全文 {link}")
        return "\n\n".join(blocks)


def _report_label(record: dict, lines: list[str]) -> str:
    marker = re.compile(r"^(?:本期研报|Original report)[：:\s]+(.+)", re.I)
    footer = next((m[1] for line in reversed(lines) if (m := marker.match(line))), "")
    label = footer or record.get("source_report_name", "")
    # Daily ingestion may renumber the PDF and its bundle on a later retry.
    # Preserve the report's own title, dates, product numbers and institution.
    if record["source"] in {"xhs_notes", "root"}:
        label = re.sub(r"^(?:\d{4}-)?\d{1,3}-(?=[A-Za-z])", "", label)
    return label


def _conflicting_source(title: str, record: dict, lines: list[str]) -> bool:
    issuer, _ = _byline(title)
    for label in (_report_label(record, lines), _report_label(record, [])):
        # Archive sources use "NN-Bank-Title" or "BCG Title". Ignore unmatched
        # labels and never look inside a report's subject, ticker or body.
        prefix = re.sub(r"^(?:\d{1,4}-){1,2}", "", label).split("-", 1)[0].strip()
        source = _issuer(prefix) or _issuer(prefix.partition(" ")[0])
        if issuer and source and issuer != source:
            return True
    return False


def _report_key(record: dict, lines: list[str]) -> str:
    """Match rewrites across days, including the older English footer format."""
    identity = document_name_key(_report_label(record, lines)) or record.get("source_report_id", "")
    return hashlib.sha256(identity.encode()).hexdigest() if identity else ""


def _article(path: Path, day: date) -> Article | None:
    record = validate_blog_archive_record(json.loads(path.read_text(encoding="utf-8")), path, day)
    if record["source"] not in SOURCES or draft_article_reason(record) or member_only_report(record):
        return None
    parser = TextBlocks()
    parser.feed(record["content"])
    parser.close()
    lines = [compact(s) for s in "".join(parser.parts).splitlines() if s.strip()]
    # WeChat's listing title is length-constrained. The body carries the full
    # editorial headline immediately after the masthead, even for rewritten titles.
    title = blog_title_core(record["title"])
    if len(lines) >= 2 and lines[0] == "外资精译":
        title = blog_title_core(lines[1])
        lines = lines[2:]
    if (not _chinese(title) or title_quality_flags(title) or len(title) > 75
            or re.search(r"(?:因为|由于|以及|达到|来自|预计|约为|仍在|意味着|却|的|在|和|与|为|至)$", title)):
        return None

    paragraphs = []
    seen = {title.rstrip("。！？"), title.partition("：")[2].rstrip("。！？")}
    for line in lines:
        if FOOTER.search(line):
            break
        value = re.sub(r"^导语\s*[：:]\s*", "", line)
        if not _chinese(value) or not END.search(value):
            continue
        value = _excerpt(value, len(value))
        if len(value) < 20 or value.rstrip("。！？") in seen:
            continue
        paragraphs.append(value)
        seen.add(value.rstrip("。！？"))
    if len(paragraphs) < 2:
        return None

    article = Article(record["slug"], record["fingerprint"], title, paragraphs,
                      _report_key(record, lines), record_expectation(record, ORIGIN),
                      issuer_conflict=_conflicting_source(title, record, lines))
    # Require at least one complete sentence on X; do not ship a headline-only link.
    lead = article.twitter_lead()
    if not _chinese(lead) or len(lead) < 20:
        return None
    return article


def _rank(items: list[Article]) -> list[Article]:
    """Prefer useful cross-border topics and figures, rotating subjects and publishers."""
    pool = []
    for item in items:
        issuer, _, headline = item.title.partition("：")
        topics = editorial_topic_labels(headline or item.title, item.paragraphs[0], SEO_INDUSTRY_RULES)
        topic = topics[0] if topics else "综合"
        lead = item.twitter_lead()
        score = (3 * bool(re.search(r"中国|美国|美联储|香港|全球|亚太|欧洲|跨境|出口|AI|芯片|汇率|贸易", item.title))
                 + 2 * bool(re.search(r"\d(?:%|万|亿|倍|美元|个基点)", item.title))
                 + 2 * bool(re.search(r"美联储|加拿大|美元利率|住房|房贷|租金|教育|就业|税率|通胀|人工智能|算力|半导体", item.title))
                 + 2 * bool(re.search(r"\d(?:%|万|亿|倍|美元|个基点)", lead))
                 + (len(lead) >= 65)
                 + bool(re.search(r"却|为何|如何|但|反而", item.title)))
        pool.append((score, issuer, topic, item))
    by_issuer, by_topic = Counter(), Counter()
    result = []
    while pool:
        best = max(pool, key=lambda row: row[0] - 4 * by_issuer[row[1]] - 3 * by_topic[row[2]])
        pool.remove(best)
        _, issuer, topic, item = best
        by_issuer[issuer] += 1
        by_topic[topic] += 1
        result.append(item)
    return result


def candidates(today: date, days: int = 3) -> list[Article]:
    """Use archive publication dates directly (the Daily source offset is already applied)."""
    result, seen, aliases = [], set(), {}
    for offset in range(days):
        day = today - timedelta(days=offset)
        folder = ARCHIVE / day.strftime("%Y%m%d")
        if folder.is_symlink():
            continue
        batch = []
        for path in sorted(folder.glob("*.json")):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                item = _article(path, day)
            except (ValueError, TypeError, IndexError):
                # A malformed, blocked or incomplete shard cannot authorize publication.
                continue
            if item:
                batch.append(item)
        for item in _rank(batch):
            if item.report_key:
                aliases.setdefault(item.report_key, []).append((item.slug, item.title))
            keys = {item.fingerprint, document_name_key(item.title), item.paragraphs[0]}
            if item.report_key:
                keys.add(item.report_key)
            if not keys.intersection(seen):
                result.append(item)
                seen.update(keys)
    return [replace(item,
                    related_slugs=tuple(slug for slug, _ in aliases.get(item.report_key, ())),
                    related_titles=tuple(title for _, title in aliases.get(item.report_key, ())))
            for item in result]


def is_public(article: Article) -> bool:
    """Require HTTP 200, an exact canonical and the site's rendered body/reference hash."""
    def fetch(url, path, **kwargs):
        kwargs.update(max_time=8, connect_timeout=4, max_total_time=8)
        return fetch_release_asset(url, path, **kwargs)

    if not article._expectation or article._expectation.get("slug") != article.slug:
        return False
    return verify_live({"origin": ORIGIN, "records": [article._expectation]}, fetch=fetch)
