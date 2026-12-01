"""Parse WIPO Publications and the ECB Working Paper Series on their official sites."""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
from html import unescape
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET


ECB_PAPER = re.compile(r"/{1,2}pub/pdf/scpwps/ecb\.wp([1-9][0-9]*)~[a-f0-9]{10}\.en\.pdf")
WIPO_PAPER = re.compile(r"/edocs/pubdocs/en/[A-Za-z0-9][A-Za-z0-9_.-]*\.pdf")
WIPO_DETAILS = "/publications/en/details.jsp"
HOSTS = {"ecb": {"ecb.europa.eu", "www.ecb.europa.eu"}, "wipo": {"wipo.int", "www.wipo.int"}}

TECH = re.compile(r"\b(?:artificial intelligence|ai|machine learning|deep learning|neural networks?|"
                  r"large language models?|generative models?|robotics?|digitali[sz]ation|"
                  r"digital (?:transformation|technolog\w*|adoption|skills)|semiconductors?|"
                  r"quantum computing|data cent(?:er|re)s?|technology (?:transfer|adoption)|"
                  r"(?:frontier|emerging|green) technolog\w*|patent (?:landscapes?|analytics))\b", re.I)
INNOVATION = re.compile(r"\b(?:innovation|innovative|technolog\w*|patents?|patenting|"
                        r"r\s*&\s*d|research and development|ip insights)\b", re.I)
EVIDENCE = re.compile(r"\b(?:evidence|empirical|estimat\w*|indicators?|survey\w*|data(?:set)?s?|"
                      r"quantitative|statistics?|case stud\w*|econometric\w*|methodolog\w*|"
                      r"identif\w*|experiment\w*|measur\w*|filings?|model\w*|patenting trends)\b", re.I)
CHINA = re.compile(r"\b(?:china|chinese)\b", re.I)
CHINA_ECONOMY = re.compile(r"\b(?:econom\w*|industr\w*|firm\w*|labor|labour|employment|financial|"
                           r"productivity|polic\w*|trade|export\w*|manufactur\w*|investment|capital|market\w*)\b", re.I)
OUT_OF_SCOPE = re.compile(r"\b(?:guide(?:book)?|handbook|brochure|executive (?:summary|version)|"
                          r"schedule of fees|protocol relating|administrative instructions|workforce \d{4}|"
                          r"action plan|internal progress report|promotional)\b", re.I)
WIPO_SERIES = re.compile(r"\b(?:world intellectual property (?:report|indicators)|global innovation index|"
                         r"wipo (?:technology trends|ip facts and figures)|patent landscape reports?)\b", re.I)


def _official_url(url: str, institution: str):
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f]", url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc.lower() not in HOSTS.get(institution, ()):
        return None
    return parts


def _wipo_publication_id(url: str) -> str:
    parts = _official_url(url, "wipo")
    if parts and parts.path == WIPO_DETAILS and not parts.fragment:
        match = re.fullmatch(r"id=([1-9][0-9]*)", parts.query)
        if match:
            return match[1]
    return ""


def validate_research_pdf_url(url: str, institution: str) -> bool:
    """Check a candidate or redirect's final URL against the publisher's English PDF series."""
    parts = _official_url(url, institution)
    if not parts or parts.query or parts.fragment:
        return False
    pattern = ECB_PAPER if institution == "ecb" else WIPO_PAPER
    return bool(pattern.fullmatch(parts.path))


def _publication_date(raw: str, institution: str) -> str:
    try:
        value = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        try:
            value = datetime.strptime(raw, "%a, %d %b %Y")
        except ValueError:
            return ""
    if institution == "wipo" or value.tzinfo is None:
        return value.date().isoformat()
    return value.isoformat()


def _matches_topic(institution: str, title: str, description: str) -> bool:
    if OUT_OF_SCOPE.search(title):
        return False
    if institution == "wipo" and WIPO_SERIES.search(title):
        return True
    text = title + " " + description
    if (TECH.search(title) or INNOVATION.search(title)) and EVIDENCE.search(text):
        return True
    if CHINA.search(title) and CHINA_ECONOMY.search(text) and EVIDENCE.search(text):
        return True
    # Admit research with an uninformative headline only when its opening
    # abstract actually identifies the technology as a subject of analysis.
    opening = re.split(r"[.!?]\s", description.strip(), maxsplit=1)[0][:350]
    return bool(TECH.search(opening) and EVIDENCE.search(text))


def parse_research_feed(institution: str, raw_xml_bytes: bytes) -> list[dict]:
    """Return every identifiable dated publication, including off-topic feed-health evidence."""
    if institution not in HOSTS:
        raise ValueError(f"Unknown institutional research feed: {institution}")
    root = ET.fromstring(raw_xml_bytes)
    rows = []
    seen = set()
    for item in root.findall("./channel/item"):
        title = " ".join(unescape(item.findtext("title") or "").split())
        link = (item.findtext("link") or "").strip()
        day = _publication_date((item.findtext("pubDate") or "").strip(), institution)
        if not title or not day:
            continue
        if institution == "wipo":
            guid = _wipo_publication_id(link)
            rss_guid = (item.findtext("guid") or "").strip()
            if not guid or (rss_guid and rss_guid != guid):
                continue
            link = f"https://www.wipo.int{WIPO_DETAILS}?id={guid}"
        else:
            if not validate_research_pdf_url(link, institution):
                continue
            path = "/" + urlsplit(link).path.lstrip("/")
            guid = "ecb-wp-" + ECB_PAPER.fullmatch(path)[1]
            link = "https://www.ecb.europa.eu" + path
        if guid in seen:
            continue
        seen.add(guid)
        description = unescape(item.findtext("description") or "")
        rows.append({"title": title, "link": link, "guid": guid, "date": day,
                     "research_topic": _matches_topic(institution, title, description)})
    return rows


class _WipoDownload(HTMLParser):
    """WIPO groups Read online and Download under the same div#download."""
    def __init__(self):
        super().__init__()
        self.div_depth = 0
        self.heading = None
        self.in_download_section = False
        self.href = ""
        self.label = []
        self.links = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "div":
            if self.div_depth or attrs.get("id") == "download":
                self.div_depth += 1
        if not self.div_depth:
            return
        if re.fullmatch(r"h[1-6]", tag):
            self.heading = []
            self.in_download_section = False
        elif tag == "a" and self.in_download_section:
            self.href = attrs.get("href") or ""
            self.label = []

    def handle_data(self, data):
        if self.heading is not None:
            self.heading.append(data)
        if self.href:
            self.label.append(data)

    def handle_endtag(self, tag):
        if not self.div_depth:
            return
        if re.fullmatch(r"h[1-6]", tag) and self.heading is not None:
            self.in_download_section = "".join(self.heading).strip().casefold() == "download"
            self.heading = None
        elif tag == "a" and self.href:
            if "".join(self.label).strip().casefold() == "english":
                self.links.append(self.href)
            self.href = ""
        elif tag == "div":
            self.div_depth -= 1
            if not self.div_depth:
                self.in_download_section = False
                self.heading = None
                self.href = ""


def wipo_pdf_candidates(html: str, base_url: str, publication_url: str) -> list[str]:
    """Take the unique English PDF from the RSS publication's own download panel."""
    publication_id = _wipo_publication_id(publication_url)
    if not publication_id or publication_id != _wipo_publication_id(base_url):
        return []
    parser = _WipoDownload()
    parser.feed(html)
    parser.close()
    candidates = set()
    for href in parser.links:
        url = urljoin(base_url, href)
        if validate_research_pdf_url(url, "wipo"):
            candidates.add(url)
    return list(candidates) if len(candidates) == 1 else []
