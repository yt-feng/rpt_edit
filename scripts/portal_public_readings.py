"""Return one already published Chinese reading linked in both directions.

The caller checks the public report response (including X-Robots-Tag) first.
Only the public BlogPosting metadata is used for the card, never article text.
"""
from __future__ import annotations

from concurrent.futures import Future
from datetime import date, datetime, timedelta, timezone
from html.parser import HTMLParser
import json
import re
from threading import BoundedSemaphore, Thread
import unicodedata


BLOG_PATH = re.compile(r"/blog/(20[0-9]{6})-[a-f0-9]{16}\.html")
WAIT_SECONDS = 5
_SLOTS = BoundedSemaphore(4)
_BLOCKED = re.compile(r"\b(?:none|noindex|nofollow|nosnippet|noarchive|unavailable_after)\b|max-snippet:\s*0\b", re.I)
_UNSAFE = re.compile(
    r"[<>@\\]|://|www\.|jefferies|富瑞|\bjef\b|(?:token|signature|key)\s*="
    r"|(?<![0-9])1[3-9][0-9]{9}(?![0-9])|\b[a-f0-9]{24,}\b", re.I,
)


def _text(value: str, limit: int) -> str:
    normalized = unicodedata.normalize("NFKC", value)
    if (_UNSAFE.search(normalized) or max(len(normalized), len(value)) > limit
            or any(unicodedata.category(c) in ("Cc", "Cf", "Cs") for c in value)):
        return ""
    return " ".join(value.split())


class _Page(HTMLParser):
    """Read the builder's JSON-LD and the two public source link blocks."""

    def __init__(self, content: bytes):
        super().__init__()
        self.canonical = []
        self.bodies = []
        self.graph = []
        self.links = []
        self.block = None
        self.schema = False
        self.blocked = False
        if len(content) > 512 * 1024:
            raise ValueError("Oversized public page")
        self.feed(content.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta" and a.get("name", "").lower() in ("robots", "googlebot", "bingbot"):
            if _BLOCKED.search(a.get("content", "")):
                self.blocked = True
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonical.append(a.get("href"))
        elif tag == "script" and not self.bodies:
            self.schema = a.get("type") == "application/ld+json"
        elif tag == "body":
            self.bodies.append(a)
        elif (tag, a.get("class")) in (("section", "report-interpretations"), ("aside", "blog-source-card")):
            self.block = tag
        elif tag == "a" and self.block and "nofollow" not in a.get("rel", "").lower().split():
            self.links.append((self.block, a.get("href")))

    def handle_data(self, data):
        if self.schema:
            self.graph.extend(json.loads(data)["@graph"])

    def handle_endtag(self, tag):
        if tag == "script":
            self.schema = False
        if tag == self.block:
            self.block = None

    def node(self, kind, canonical, page, source):
        body, = self.bodies
        node, = (entry for entry in self.graph if entry.get("@type") == kind)
        if (self.blocked or self.canonical != [canonical] or node.get("url") != canonical
                or body.get("data-page") != page or body.get("data-source") != source):
            raise ValueError("Not a canonical public page")
        return node


def _fetch(get, path):
    # PublicSite.get can retry transport failures. Bound the caller's extra wait
    # and outstanding requests even when an optional read outlives its deadline.
    result = Future()
    if not _SLOTS.acquire(blocking=False):
        return None

    def read():
        try:
            result.set_result(get(path))
        except Exception:
            result.set_result(None)
        finally:
            _SLOTS.release()

    try:
        Thread(target=read, daemon=True).start()
    except RuntimeError:
        _SLOTS.release()
        return None
    return result.result(timeout=WAIT_SECONDS)


def readings_from_page(content: bytes, origin: str, rid: str, get) -> dict[str, str] | None:
    """Check the first/newest interpretation only. Missing evidence leaves the report intact."""
    try:
        origin = origin.rstrip("/")
        if (not re.fullmatch(r"https://[a-zA-Z0-9.-]+", origin) or not re.fullmatch(r"[a-f0-9]{24}", rid)
                or b'"subjectOf"' not in content):
            return None
        url = origin + "/reports/" + rid + ".html"
        report = _Page(content)
        source = report.node("Report", url, "seo-report", "catalog")
        if (source["identifier"] != rid or source["@id"] != url + "#report"
                or report.bodies[0].get("data-report-id") != rid):
            return None
        candidate = source["subjectOf"][0]
        target = candidate["url"]
        path = target.removeprefix(origin)
        match = BLOG_PATH.fullmatch(path)
        if (not match or target != origin + path or candidate["@type"] != "BlogPosting"
                or ("section", target) not in report.links):
            return None
        day = datetime.strptime(match[1], "%Y%m%d").date()
        if day > datetime.now(timezone(timedelta(hours=8))).date():
            return None

        response = _fetch(get, path)
        if (response is None or response.status_code != 200 or getattr(response, "history", None)
                or getattr(response, "url", target) != target):
            return None
        headers = {k.lower(): v for k, v in response.headers.items()}
        if (headers.get("content-type", "").split(";")[0].strip().lower() != "text/html"
                or headers.get("location") or _BLOCKED.search(headers.get("x-robots-tag", ""))):
            return None
        blog = _Page(response.content)
        article = blog.node("BlogPosting", target, "blog-article", "blog")
        citation = article["citation"]
        if (article["headline"] != candidate["headline"] or article["inLanguage"] != "zh-Hans"
                or date.fromisoformat(article["datePublished"]) != day
                or citation["@type"] != "Report" or citation["url"] != url
                or citation["@id"] != source["@id"] or article["isBasedOn"]["@id"] != source["@id"]
                or blog.links != [("aside", url)]):
            return None
        title = _text(article["headline"].removesuffix(" | KC桌面"), 160)
        description = _text(article["description"].removesuffix(" 本文由KC桌面整理发布。"), 300)
        if (title and description and "中文解读及来源信息。" not in description
                and description not in ("本文由KC桌面整理发布。", "KC桌面每日研究文章与研报存档。")):
            return {"path": path, "title": title, "description": description}
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, TimeoutError, RecursionError):
        return None
    return None


def public_article(path, origin, catalog, get):
    """Resolve a landing page independently of any report-to-article relationship."""
    try:
        if not BLOG_PATH.fullmatch(path) or not re.fullmatch(r"https://[a-zA-Z0-9.-]+", origin):
            return None
        target = origin + path
        response = _fetch(get, path)
        if (not response or response.status_code != 200 or response.url != target
                or getattr(response, "history", None)):
            return None
        headers = {k.lower(): v for k, v in response.headers.items()}
        if (headers.get("content-type", "").split(";")[0].strip().lower() != "text/html"
                or headers.get("location") or _BLOCKED.search(headers.get("x-robots-tag", ""))):
            return None
        page = _Page(response.content)
        article = page.node("BlogPosting", target, "blog-article", "blog")
        title = _text(article["headline"].removesuffix(" | KC桌面"), 160)
        if not title or article["inLanguage"] != "zh-Hans":
            return None
        result = dict(path=path, title=title)
        citation = article.get("citation")
        if isinstance(citation, dict) and citation.get("@type") == "Report":
            url = citation.get("url", "")
            match = re.fullmatch(re.escape(origin) + r"/reports/([a-f0-9]{24})\.html", url)
            if (match and match[1] in catalog and citation.get("@id") == url + "#report"
                    and article.get("isBasedOn", {}).get("@id") == citation["@id"]
                    and page.links == [("aside", url)]):
                result["cites"] = match[1]
        return result
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, TimeoutError, RecursionError):
        return None
