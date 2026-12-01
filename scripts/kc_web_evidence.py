"""Retrieve public primary-source passages for KC commentary with DeepSeek Search and Fetch."""
from __future__ import annotations

from datetime import date, datetime
import logging
import re
import time
import textwrap
from urllib.parse import parse_qsl, urlsplit

import requests

from build_research_news_snapshot import canonical_url, clean_text

API = "https://api.deepseek.com"
LOG = logging.getLogger(__name__)
# Attribute by the publisher's own hostname, never the search result's display name.
PUBLISHERS = {
    "oecd.org": "经合组织", "wipo.int": "世界知识产权组织", "nist.gov": "美国国家标准与技术研究院",
    "worldbank.org": "世界银行", "openknowledge.worldbank.org": "世界银行", "data.worldbank.org": "世界银行",
    "bis.org": "国际清算银行", "ecb.europa.eu": "欧洲央行", "federalreserve.gov": "美联储",
    "nber.org": "美国国家经济研究局", "bls.gov": "美国劳工统计局", "bea.gov": "美国经济分析局",
    "wto.org": "世界贸易组织", "unctad.org": "联合国贸发会议", "adb.org": "亚洲开发银行",
    "itu.int": "国际电信联盟", "iea.org": "国际能源署", "irena.org": "国际可再生能源署",
    "hai.stanford.edu": "斯坦福大学以人为本人工智能研究院", "stats.gov.cn": "中国国家统计局",
    "imf.org": "国际货币基金组织", "unido.org": "联合国工业发展组织", "unesco.org": "联合国教科文组织",
    "fao.org": "联合国粮农组织", "ec.europa.eu": "欧盟委员会", "eia.gov": "美国能源信息署",
}
COMMON = set("the and for with from about data report research study analysis evidence latest trend official "
             "market outlook impact effect global statistics empirical this that their have "
             "page home www world bank oecd wipo nist".split())
MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
DATELINE = re.compile(
    rf"(?im)^[ \t#>*_-]*(?:(?:published(?: on)?|release date|publication date|发布日期|发布时间)[ \t]*[:：]?[ \t]*)?"
    rf"(\d{{4}}-\d{{2}}-\d{{2}}|\d{{4}}年\d{{1,2}}月\d{{1,2}}日|{MONTH}\.? \d{{1,2}},? \d{{4}}|\d{{1,2}} {MONTH}\.? \d{{4}})"
    rf"[ \t.*]*(?:$|\|)"
)
BOILERPLATE = re.compile(r"access denied|verify you are human|enable javascript|subscribe to our newsletter|"
                         r"accept all cookies|manage cookies|skip to main content|page not found", re.I)
NAVIGATION = re.compile(r"/(?:search|login|signin|redirect|events?|about-us|contact-us)(?:/|$)", re.I)
PRIVATE_PARAM = re.compile(r"token|signature|password|credential|api[_-]?key|redirect|^url$|^next$", re.I)


def _request(client, operation, body, key):
    for attempt in range(2):
        try:
            response = client.post(f"{API}/v1/tools/{operation}", json=body,
                                   headers={"Authorization": f"Bearer {key}"},
                                   timeout=(5, 20), allow_redirects=False)
            if response.status_code == 200:
                payload = response.json()
                return payload if isinstance(payload, dict) else {}
            if attempt == 0 and (response.status_code in (408, 429) or 500 <= response.status_code < 600):
                time.sleep(1)
                continue
            LOG.warning("DeepSeek %s returned HTTP %s", operation, response.status_code)
        except (requests.RequestException, ValueError):
            LOG.warning("DeepSeek %s response unavailable", operation)
        break
    return {}


def _terms(text):
    normalized = text.lower()
    for phrase, alias in (("artificial intelligence", "ai"), ("人工智能", "ai"), ("中国", "china")):
        normalized = normalized.replace(phrase, f"{phrase} {alias} ")
    words = {w.removesuffix("s") if len(w) > 4 else w for w in re.findall(r"[a-z][a-z0-9-]+", normalized)}
    for phrase in re.findall(r"[\u3400-\u9fff]+", normalized):
        words.update(phrase[i:i + 2] for i in range(len(phrase) - 1))
    return words - COMMON


def _published(content):
    match = DATELINE.search(content[:2500])
    if match:
        raw = match[1].replace(",", "").replace(".", "")
        for fmt in ("%Y-%m-%d", "%Y年%m月%d日", "%B %d %Y", "%b %d %Y", "%d %B %Y", "%d %b %Y"):
            try:
                return datetime.strptime(raw, fmt).date()
            except ValueError:
                pass
    return None


def source_url(value: str) -> str:
    """Return the canonical public primary-source article URL, or an empty string."""
    url = canonical_url(value)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").removeprefix("www.")
    if host not in PUBLISHERS or NAVIGATION.search(parsed.path):
        return ""
    if any(PRIVATE_PARAM.search(k) for k, _ in parse_qsl(parsed.query)):
        return ""
    return url


def _candidate(result, as_of):
    url = source_url(result.get("url"))
    if not url:
        return None
    publisher = PUBLISHERS[urlsplit(url).hostname.removeprefix("www.")]
    indexed = result.get("date")
    if indexed:
        try:
            if datetime.fromisoformat(indexed.replace("Z", "+00:00")).date() > as_of:
                return None
        except (ValueError, AttributeError):
            return None
    score = result.get("rerank_score")
    if type(score) not in (int, float) or not 1.5 <= score <= 3:
        return None
    search_title = result.get("title")
    if not isinstance(search_title, str) or not search_title.strip():
        return None
    return url, publisher, search_title


def _relevant_passage(content, title, query_terms):
    paragraphs = []
    for line in content[:160000].splitlines():
        if line.startswith(("#", "![")) or BOILERPLATE.search(line):
            continue
        line = re.sub(r"\[([^\]]{1,300})\]\([^)]+\)", r"\1", line)
        text = clean_text(line, 3500)
        if len(text) < 75 or text.count("|") > 6:
            continue
        for excerpt in textwrap.wrap(text, width=550):
            matched = query_terms & _terms(excerpt)
            if matched and len(excerpt) >= 75:
                paragraphs.append((len(matched), excerpt, matched))
    if not paragraphs:
        return ""
    # Only extracted page prose can become evidence. Search snippets and
    # generated search summaries are deliberately never inputs to this step.
    strongest = sorted(paragraphs, key=lambda row: row[0], reverse=True)[:2]
    covered = _terms(title) | set.union(*(row[2] for row in strongest))
    if len(covered & query_terms) < min(2, len(query_terms)):
        return ""
    selected = {row[1] for row in strongest}
    return "\n[…]\n".join(dict.fromkeys(row[1] for row in paragraphs if row[1] in selected))


def find_evidence(query: str, *, api_key: str, base_url: str, as_of: date, session=None) -> list[dict]:
    """Fetch up to two source extracts for public keywords supplied by the caller."""
    if not api_key or not isinstance(base_url, str) or base_url.rstrip("/") not in (API, API + "/v1"):
        return []
    if not isinstance(query, str) or not 1 <= len(query) <= 128 or re.search(r"[\r\n\x00-\x1f@:/\\]", query):
        return []
    query = " ".join(query.split())
    keywords = _terms(query)
    if not keywords:
        return []
    client = session if session is not None else requests
    search = _request(client, "search", {"query": query, "count": 25, "need_content": False}, api_key)
    results = search.get("results")
    if not isinstance(results, list):
        return []
    candidates = {}
    for result in results:
        if isinstance(result, dict) and (entry := _candidate(result, as_of)):
            candidates.setdefault(entry[0], entry[1:])
    # Prefer independent publishers for the two reads while preserving search rank.
    ordered = list(candidates)
    if len(ordered) > 1:
        ordered[1:] = sorted(ordered[1:], key=lambda url: candidates[url][0] == candidates[ordered[0]][0])
    evidence = []
    for url in ordered[:2]:
        fetched = _request(client, "fetch", {"url": url}, api_key)
        title, content = fetched.get("title"), fetched.get("content")
        if not isinstance(title, str) or not isinstance(content, str):
            continue
        title = clean_text(title, 250)
        publisher, search_title = candidates[url]
        if not (_terms(search_title) & _terms(title)):
            continue
        published = _published(content)
        if not title or BOILERPLATE.search(title) or (published and published > as_of):
            continue
        passage = _relevant_passage(content, title, keywords)
        if passage:
            evidence.append({"title": title, "publisher": publisher, "url": url,
                             "date": published.isoformat() if published else "", "passage": passage})
    return evidence
