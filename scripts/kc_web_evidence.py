"""Retrieve public primary-source passages for KC commentary with DeepSeek Search and Fetch."""
from __future__ import annotations

from datetime import date, datetime
from difflib import SequenceMatcher
from email.parser import BytesHeaderParser
from html.parser import HTMLParser
import logging
import os
import re
import subprocess
import time
import textwrap
import unicodedata
from urllib.parse import parse_qsl, unquote, urlencode, urljoin, urlsplit, urlunsplit

import requests

from build_research_news_snapshot import canonical_url, clean_text

API = "https://api.deepseek.com"
LOG = logging.getLogger(__name__)
# Attribute by the publisher's own hostname, never the search result's display name.
PUBLISHERS = {
    "usgs.gov": "美国地质调查局", "semiconductors.org": "美国半导体行业协会",
    "semi.org": "国际半导体产业协会", "sec.gov": "美国证券交易委员会",
    "oecd.org": "经合组织", "wipo.int": "世界知识产权组织", "nist.gov": "美国国家标准与技术研究院",
    "worldbank.org": "世界银行", "openknowledge.worldbank.org": "世界银行", "data.worldbank.org": "世界银行",
    "bis.org": "国际清算银行", "ecb.europa.eu": "欧洲央行", "federalreserve.gov": "美联储",
    "nber.org": "美国国家经济研究局", "bls.gov": "美国劳工统计局", "bea.gov": "美国经济分析局",
    "wto.org": "世界贸易组织", "unctad.org": "联合国贸发会议", "adb.org": "亚洲开发银行",
    "itu.int": "国际电信联盟", "iea.org": "国际能源署", "irena.org": "国际可再生能源署",
    "hai.stanford.edu": "斯坦福大学以人为本人工智能研究院", "stats.gov.cn": "中国国家统计局",
    "imf.org": "国际货币基金组织", "unido.org": "联合国工业发展组织", "unesco.org": "联合国教科文组织",
    "oecd.ai": "经合组织人工智能政策观察平台", "epo.org": "欧洲专利局", "ncses.nsf.gov": "美国国家科学与工程统计中心",
    "ons.gov.uk": "英国国家统计局", "census.gov": "美国人口普查局", "digital-strategy.ec.europa.eu": "欧盟委员会",
    "publications.jrc.ec.europa.eu": "欧盟联合研究中心", "joint-research-centre.ec.europa.eu": "欧盟联合研究中心",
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
NAVIGATION = re.compile(r"/(?:search|login|signin|redirect(?:ion)?|linkout|outbound|events?|about-us|contact-us)(?:[./;]|$)", re.I)
PRIVATE_PARAM = re.compile(r"token|signature|password|credential|api[_-]?key|redirect|^(?:url|next|dest(?:ination)?|target|return_?url|continue)$", re.I)
# Keep the public subject intact. Where the subject has specialist primary
# publishers, narrow a second search only after an open search yields no usable page.
TOPIC_SITES = (
    (r"lithium|copper|critical minerals|batter(?:y|ies)|metal supply|锂|铜|电池", ("usgs.gov", "iea.org", "eia.gov")),
    (r"patent|intellectual property|trademark|专利|知识产权", ("wipo.int", "epo.org", "oecd.org")),
    (r"\bai\b|artificial intelligence|machine learning|generative|人工智能", ("oecd.org", "ec.europa.eu", "hai.stanford.edu", "nist.gov")),
    (r"semiconductor|microelectronic|quantum|chip|半导体", ("semi.org", "semiconductors.org", "nist.gov")),
    (r"research and development|r&d|innovat|productivity|创新", ("oecd.org", "ncses.nsf.gov", "nber.org")),
    (r"broadband|telecom|connectivity|通信", ("itu.int", "oecd.org", "ec.europa.eu")),
    (r"renewable|energy|electricity|能源", ("iea.org", "irena.org", "eia.gov")),
    (r"monetary|central bank|interest rate|inflation|credit|banking|通胀|利率", ("federalreserve.gov", "ecb.europa.eu", "bis.org")),
    (r"labou?r|employment|wages|workforce|就业|工资", ("bls.gov", "oecd.org", "nber.org")),
    (r"tariff|trade|export|import|supply chain|关税|出口", ("wto.org", "unctad.org", "oecd.org")),
    (r"food|agricultur|farming|农业|粮食", ("fao.org", "oecd.org", "worldbank.org")),
)


def _scoped_query(query):
    compiled = query
    for pattern, sites in TOPIC_SITES:
        if not re.search(pattern, query, re.I):
            continue
        for index, host in enumerate(sites):
            clause = (" OR " if index else " ") + "site:" + host
            if len(compiled + clause) > 128:
                break
            compiled += clause
        break
    return compiled


def _same_report(original, candidate):
    """Match title wrappers, publisher suffixes, filename slugs and small punctuation edits."""
    if not original or not candidate:
        return False
    def words(text):
        text = unicodedata.normalize("NFKC", unquote(text)).casefold()
        text = re.sub(r"(?:[-_][0-9a-f]{8,64})?\.(?:pdf|html?)$", "", text)
        return re.findall(r"[^\W_]+", text)
    left, right = words(original), words(candidate)
    if not left or not right:
        return False
    years = [set(re.findall(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])", " ".join(side))) for side in (left, right)]
    if years[0] and years[1] and years[0].isdisjoint(years[1]):
        return False
    a, b = " ".join(left), " ".join(right)
    if a == b:
        return True
    short, long = sorted((a, b), key=len)
    if len(short.replace(" ", "")) < 9:
        return False
    if (" " + short + " ") in (" " + long + " "):
        return True
    match = SequenceMatcher(None, left, right, autojunk=False).find_longest_match()
    # Allow a site header and a file prefix to wrap the same underlying title.
    # Distinct subjects in otherwise identical titles (e.g. households vs firms)
    # remain independent.
    wrappers = {"pdf", "wipo", "oecd", "ecb", "bcg", "bis", "adb", "imf", "eurostat", "statistics", "explained",
                "report", "publication", "research", "working", "paper", "en", "english"}
    remaining_left = set(left[:match.a] + left[match.a + match.size:]) - wrappers
    remaining_right = set(right[:match.b] + right[match.b + match.size:]) - wrappers
    if remaining_left and remaining_right:
        return False
    return match.size >= 4 and match.size >= 0.8 * min(len(left), len(right))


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
    path = unquote(parsed.path)
    if host not in PUBLISHERS or NAVIGATION.search(path) or path.startswith("//") or "\\" in path:
        return ""
    parameters = []
    for key, value in parse_qsl(parsed.query, keep_blank_values=True):
        if key.casefold() in {"hubs_content", "hubs_content-cta", "list_view"}:
            continue
        if PRIVATE_PARAM.search(key) or re.match(r"(?:https?:)?//", unquote(value).strip(), re.I):
            return ""
        parameters.append((key, value))
    return urlunsplit(parsed._replace(query=urlencode(parameters)))


def _source_identity(url, excluded_title, excluded_url):
    if not url or url == excluded_url:
        return ""
    parsed = urlsplit(url)
    slugs = [part for part in parsed.path.split("/") if len(re.findall(r"[^\W_]+", unquote(part))) >= 3]
    slugs.extend(value for key, value in parse_qsl(parsed.query) if key.casefold() in {"title", "slug"})
    if any(_same_report(excluded_title, part) for part in slugs):
        return ""
    host = parsed.hostname.removeprefix("www.")
    return "欧盟统计局" if host == "ec.europa.eu" and parsed.path.startswith("/eurostat/") else PUBLISHERS[host]


def _candidate(result, as_of, excluded_title, excluded_url):
    url = source_url(result.get("url"))
    publisher = _source_identity(url, excluded_title, excluded_url)
    if not publisher:
        return None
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
    if not isinstance(search_title, str) or not search_title.strip() or _same_report(excluded_title, search_title):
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
    # Institutional studies often qualify earlier figures later in the paper.
    # Keep the strongest qualifying paragraph and a relevant closing observation.
    qualification = re.compile(r"\b(however|whereas|in contrast|overall|nevertheless|limitation)\b|但(?:是|仍)|不过", re.I)
    for _, excerpt, _ in sorted(paragraphs, key=lambda row: row[0], reverse=True):
        if qualification.search(excerpt):
            selected.add(excerpt)
            break
    final_observation = next((row[1] for row in reversed(paragraphs) if row[0] >= min(2, len(query_terms))), None)
    if final_observation:
        selected.add(final_observation)
    return "\n[…]\n".join(dict.fromkeys(row[1] for row in paragraphs if row[1] in selected))


def _search_candidates(client, query, api_key, as_of, excluded_title, excluded_url):
    search = _request(client, "search", {"query": query, "count": 25, "need_content": False}, api_key)
    results = search.get("results")
    if not isinstance(results, list):
        return None
    candidates = {}
    for result in results:
        if isinstance(result, dict) and (entry := _candidate(result, as_of, excluded_title, excluded_url)):
            candidates.setdefault(entry[0], entry)
    return list(candidates.values())


HTML_LIMIT = 2 * 1024 * 1024
HEADER_LIMIT = 48 * 1024
PUBLISHER_SECONDS = 12


class _ArticleHTML(HTMLParser):
    """Keep article paragraphs and datelines, excluding navigation, hidden UI and link lists."""
    VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
    IGNORED = {"aside", "nav", "footer", "form", "button", "svg", "script", "style", "noscript", "template", "dialog", "iframe"}

    def __init__(self):
        super().__init__()
        self.stack = []
        self.fields = []
        self.metadata_date = ""
        self.article_count = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if len(self.stack) > 256:
            raise ValueError("publisher_html_depth")
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or attrs.get("itemprop") or "").lower()
            if key in {"article:published_time", "datepublished", "dc.date.issued", "dcterms.issued", "citation_publication_date"}:
                self.metadata_date = self.metadata_date or (attrs.get("content") or "")
        if tag in self.VOID:
            return
        if tag == "p" and self.stack and self.stack[-1][0] == "p":
            self.handle_endtag("p")
        _, hidden, scope, in_link, field = self.stack[-1] if self.stack else ("", False, 0, False, None)
        role = attrs.get("role")
        hidden = hidden or tag in self.IGNORED or role in {"navigation", "banner", "contentinfo", "complementary"} or (
            "hidden" in attrs or attrs.get("aria-hidden") == "true")
        if not hidden:
            if tag == "article" or role == "article":
                self.article_count += 1
                scope = self.article_count + 1
            elif tag == "main" or role == "main":
                scope = max(1, scope)
            semantic_date = bool(re.search(r"\b(?:published|publication-date|article-date|date-published)\b",
                                           (attrs.get("class") or "") + " " + (attrs.get("itemprop") or ""), re.I))
            if tag in {"p", "h1", "title", "time"} or semantic_date:
                # Keep markup positions and text separately so links cannot supply the bulk of a paragraph.
                field = ["time" if semantic_date else tag, scope, [], 0]
                self.fields.append(field)
                if tag == "time" and attrs.get("datetime"):
                    field[2].append(attrs["datetime"] + " ")
        self.stack.append((tag, hidden, scope, in_link or tag == "a", field))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self.stack:
            _, hidden, _, in_link, field = self.stack[-1]
            if not hidden and field is not None:
                field[2].append(data)
                if in_link:
                    field[3] += len(data.strip())

    def article(self):
        titles, headings, dates, paragraphs = [], [], [], []
        for tag, scope, pieces, linked in self.fields:
            text = " ".join("".join(pieces).split())
            if not text:
                continue
            if tag == "p" and len(text) >= 75 and linked < len(text) / 2:
                paragraphs.append((scope, text))
            elif tag == "h1":
                headings.append((scope, text))
            elif tag == "title":
                titles.append(text)
            elif tag == "time" or (tag == "p" and _published(text)):
                dates.append((scope, text))
        if not paragraphs or len({h for _, h in headings}) > 1:
            return {}
        sections = {level for level, _ in paragraphs}
        matched = {level for level, _ in headings} & sections
        if matched:
            scope = max(matched)
        elif len(sections) == 1 and (headings or max(sections) >= 1):
            scope = next(iter(sections))
        else:
            return {}
        headings = [h for _, h in headings]
        title = next(iter(headings or titles), "")
        dateline = self.metadata_date or next((t for level, t in dates if level == scope), "")
        iso = re.match(r"^([0-9]{4}[-/][0-9]{2}[-/][0-9]{2})(?:T|\s|$)", dateline)
        if iso:
            dateline = iso[1].replace("/", "-")
        content = [dateline, *("# " + h for h in (*headings, *titles)),
                   *(t for level, t in paragraphs if level == scope)]
        return {"title": title, "content": "\n\n".join(content)}


def _publisher_get(url, remaining):
    """One anonymous GET. Curl enforces a wall deadline including DNS, headers and the response body."""
    # The first switch disables curlrc. Preserve the normal network route and trust
    # store while omitting application credentials, cookie jars and netrc settings.
    command = ["curl", "--disable", "--silent", "--globoff", "--proto", "=https", "--include",
               "--suppress-connect-headers", "--connect-timeout", str(min(4, remaining)), "--max-time", str(remaining),
               "--max-filesize", str(HTML_LIMIT), "--header", "Accept: text/html,application/xhtml+xml",
               "--header", "Accept-Encoding: identity", "--user-agent", "PublicResearchReader/1.0", "--", url]
    transport_env = {"path", "http_proxy", "https_proxy", "all_proxy", "no_proxy", "ssl_cert_file",
                     "ssl_cert_dir", "curl_ca_bundle", "curl_ssl_backend"}
    env = {key: value for key, value in os.environ.items() if key.lower() in transport_env}
    max_wire = HTML_LIMIT + HEADER_LIMIT
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env) as process:
        try:
            wire = process.stdout.read(max_wire + 1)
            if len(wire) > max_wire or process.wait(timeout=remaining) != 0:
                return None
        finally:
            if process.poll() is None:
                process.kill()
    while wire:
        header, sep, body = wire.partition(b"\r\n\r\n")
        if not sep or len(header) > HEADER_LIMIT:
            return None
        first, _, fields = header.partition(b"\r\n")
        status = re.fullmatch(rb"HTTP/[0-9.]+ ([0-9]{3})(?: .*)?", first)
        if not status:
            return None
        code = int(status[1])
        if 100 <= code < 200:
            wire = body
            continue
        if len(body) > HTML_LIMIT:
            return None
        return code, BytesHeaderParser().parsebytes(fields), body
    return None


def _publisher_page(start_url, publisher, excluded_title, excluded_url):
    url = source_url(start_url)
    visited = set()
    deadline = time.monotonic() + PUBLISHER_SECONDS
    try:
        for _ in range(3):  # Up to two same-publisher, individually approved redirects.
            remaining = deadline - time.monotonic()
            if remaining <= 0 or url in visited or _source_identity(url, excluded_title, excluded_url) != publisher:
                return {}
            visited.add(url)
            response = _publisher_get(url, remaining)
            if not response or time.monotonic() >= deadline:
                return {}
            status, headers, body = response
            if status in {301, 302, 303, 307, 308}:
                locations = headers.get_all("Location", [])
                if len(locations) != 1:
                    return {}
                url = source_url(urljoin(url, locations[0]))
                continue
            if status != 200 or headers.get_content_type() not in {"text/html", "application/xhtml+xml"}:
                return {}
            if headers.get("Content-Encoding", "identity").lower() != "identity":
                return {}
            parser = _ArticleHTML()
            parser.feed(body.decode(headers.get_content_charset() or "utf-8", errors="replace"))
            parser.close()
            return {**parser.article(), "url": url}
    except (OSError, ValueError, LookupError, AssertionError, subprocess.SubprocessError):
        pass
    return {}


def _read_candidate(client, entry, api_key, as_of, excluded_title, excluded_url, keywords):
    url, publisher, search_title = entry
    fetched = _request(client, "fetch", {"url": url}, api_key)
    retrieved_via = "deepseek_fetch"
    if not isinstance(fetched.get("content"), str) or not fetched["content"].strip():
        fetched = _publisher_page(url, publisher, excluded_title, excluded_url)
        url = fetched.get("url", url)
        retrieved_via = "publisher_https"
    title, content = fetched.get("title"), fetched.get("content")
    if not isinstance(title, str) or not isinstance(content, str):
        return None
    title = clean_text(title, 250)
    repeated = re.fullmatch(r"(.+?)\s+[-–—|]\s+\1", title, re.I)
    if repeated:
        title = repeated[1]
    required_terms = _terms(search_title)
    if not required_terms or len(required_terms & _terms(title)) < min(2, len(required_terms)):
        return None
    headings = re.findall(r"(?m)^# (.+)$", content[:3000])[:2]
    if any(_same_report(excluded_title, text) for text in (title, *headings)):
        return None
    published = _published(content)
    if not title or BOILERPLATE.search(title) or (published and published > as_of):
        return None
    passage = _relevant_passage(content, title, keywords)
    if not passage:
        return None
    return {"title": title, "publisher": publisher, "url": url,
            "date": published.isoformat() if published else "", "passage": passage, "retrieved_via": retrieved_via}


def find_evidence(query: str, *, api_key: str, base_url: str, as_of: date, session=None,
                  exclude_source_title: str = "", exclude_source_url: str = "") -> list[dict]:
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
    excluded_title = clean_text(exclude_source_title, 350)
    excluded_url = source_url(exclude_source_url)
    candidates = _search_candidates(client, query, api_key, as_of, excluded_title, excluded_url)
    if candidates is None:
        return []
    alternative = _scoped_query(query)
    evidence = []
    tried_urls = set()
    tried_publishers = set()
    verified_publishers = set()
    for phase in range(2):
        if phase and not evidence and alternative != query:
            # Prefer newly scoped results, with untried open results still available
            # even if the fallback search is unavailable or repeats the same URLs.
            fallback = _search_candidates(client, alternative, api_key, as_of, excluded_title, excluded_url)
            candidates = (fallback or []) + candidates
        limit = 2 if phase == 0 and alternative != query else 4
        while len(tried_urls) < limit and len(evidence) < 2:
            remaining = [entry for entry in candidates if entry[0] not in tried_urls]
            if not remaining:
                break
            # Preserve the engine's rank among equally independent publishers.
            entry = min(remaining, key=lambda row: (row[1] in verified_publishers, row[1] in tried_publishers))
            tried_urls.add(entry[0])
            tried_publishers.add(entry[1])
            page = _read_candidate(client, entry, api_key, as_of, excluded_title, excluded_url, keywords)
            if page and all(row["url"] != page["url"] for row in evidence):
                evidence.append(page)
                verified_publishers.add(entry[1])
        if len(evidence) == 2 or len(tried_urls) >= 4 or alternative == query:
            break
    return evidence
