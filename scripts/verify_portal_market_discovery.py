"""Pin and verify the public search paths serving existing paid markets."""

from collections import Counter
from hashlib import sha256
import re
from urllib.parse import urljoin, urlsplit
import xml.etree.ElementTree as ET

from audit_portal_extended_live import MetadataParser
from portal_locale_home_sitemap import LOCALE_HOMES


MARKETS = (*LOCALE_HOMES, 'ko')
SITEMAPS = ('sitemap.xml', 'sitemap-pages.xml', 'sitemap-ko.xml')
SITEMAP_NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'


class MarketPage(MetadataParser):
    def __init__(self, body):
        super().__init__()
        self.base = ''
        self.report_anchors = []
        self.alternates = []
        self.title = []
        self.descriptions = []
        self.in_head = False
        self.heading = []
        self.capture = ''
        self.anchor = None
        self.anchor_text = []
        self.ignored = 0
        self.feed(body.decode('utf-8'))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag in {'template', 'style', 'script'}:
            self.ignored += 1
        if self.ignored:
            return
        super().handle_starttag(tag, attrs)
        a = dict(attrs)
        rel = (a.get('rel') or '').lower().split()
        if tag == 'head':
            self.in_head = True
        if tag == 'base' and not self.base:
            self.base = a.get('href', '')
        if tag == 'link' and 'alternate' in rel and a.get('hreflang'):
            self.alternates.append((a['hreflang'], a.get('href', '')))
        if self.in_head and tag == 'meta':
            name = (a.get('name') or '').lower()
            if name == 'description':
                self.descriptions.append((a.get('content') or '').strip())
            elif name in {'googlebot', 'bingbot'}:
                self.robots.append(a.get('content') or '')
        if tag in {'title', 'h1'}:
            self.capture = tag
        if tag == 'a':
            self.anchor = a.get('href') if 'nofollow' not in rel and 'hidden' not in a else None
            self.anchor_text = []

    def handle_data(self, data):
        if self.ignored:
            return
        if self.capture == 'title':
            self.title.append(data)
        elif self.capture == 'h1':
            self.heading.append(data)
        if self.anchor:
            self.anchor_text.append(data)

    def handle_endtag(self, tag):
        if self.ignored:
            if tag in {'template', 'style', 'script'}:
                self.ignored -= 1
            return
        if tag == self.capture:
            self.capture = ''
        if tag == 'head':
            self.in_head = False
        if tag == 'a' and self.anchor:
            if any(char.isalnum() for char in ''.join(self.anchor_text)):
                self.report_anchors.append(self.anchor)
            self.anchor = None


def _page_and_report(raw, origin, locale, picked):
    url = f'{origin}/{locale}/'
    page = MarketPage(raw)
    base = urljoin(url, page.base)
    pattern = re.compile(rf'/(?:{re.escape(locale)}/)?reports/[a-f0-9]{{16,64}}\.html')
    candidates = []
    for href in page.report_anchors:
        target = urlsplit(urljoin(base, href))
        if (target.scheme, target.netloc) != ('https', urlsplit(origin).netloc) or not pattern.fullmatch(target.path):
            continue
        path = target.path.lstrip('/')
        if path not in picked:
            return page, path
        candidates.append(path)
    if not candidates:
        raise ValueError(f'No public report title link on {url}')
    return page, candidates[0]


def _check_bytes(body, path, pin):
    if len(body) != pin['size'] or sha256(body).hexdigest() != pin['sha256']:
        raise ValueError(f'Market discovery bytes differ from the pinned release: {path}')


def market_discovery_pins(files, read_page, origin):
    """Snapshot the four public homes, their real report links and the homepage sitemaps."""
    origin = origin.rstrip('/')
    homes = [f'{locale}/index.html' for locale in MARKETS]
    if not set(homes + list(SITEMAPS)) <= files.keys():
        return {}
    paths = set(homes) | set(SITEMAPS)
    picked = set()
    for locale, home in zip(MARKETS, homes):
        raw = read_page(home)
        _check_bytes(raw, home, files[home])
        _, report = _page_and_report(raw, origin, locale, picked)
        if report not in files:
            raise ValueError(f'Market report title points outside the published manifest: {report}')
        picked.add(report)
    return {path: {'size': files[path]['size'], 'sha256': files[path]['sha256']} for path in sorted(paths | picked)}


def _check_page(page, url, headers):
    header = next((v for k, v in headers.items() if k.lower() == 'x-robots-tag'), '')
    crawler = '*'
    directives = list(page.robots)
    for field in header.lower().split(','):
        scope = re.fullmatch(r'\s*([\w*-]+):\s*(.*)', field)
        if scope:
            crawler, field = scope.groups()
        if crawler in {'*', 'googlebot', 'bingbot'}:
            directives.append(field)
    directives = ' '.join(directives).lower()
    if re.search(r'\b(noindex|nofollow|none)\b', directives):
        raise ValueError(f'Market discovery page blocks indexing or following: {url}')
    if page.canonical != [url] or not ''.join(page.title).strip():
        raise ValueError(f'Market discovery title or canonical differs: {url}')
    if len(page.descriptions) != 1 or not page.descriptions[0]:
        raise ValueError(f'Missing or ambiguous market discovery meta description: {url}')


def _sitemap_locations(raw, root_tag, child_tag):
    root = ET.fromstring(raw)
    if root.tag != f'{{{SITEMAP_NS}}}{root_tag}':
        raise ValueError(f'Market discovery expected {root_tag}')
    return Counter(node.text for node in root.findall(f'{{{SITEMAP_NS}}}{child_tag}/{{{SITEMAP_NS}}}loc'))


def verify_market_discovery(origin, pins, get):
    """Use the existing release-pinned HTTP checker. Fetch at most 11 distinct objects."""
    if not pins:
        return {}
    origin = origin.rstrip('/')
    checked = {}

    def read(path, route=None):
        if path not in pins:
            raise ValueError(f'Missing market discovery pin: {path}')
        if path not in checked:
            address = origin + '/' + (route or path)
            response = get(address)
            if response.status_code != 200:
                raise ValueError(f'Market discovery HTTP {response.status_code}: {address}')
            _check_bytes(response.content, path, pins[path])
            checked[path] = response
        return checked[path]

    index = _sitemap_locations(read('sitemap.xml').content, 'sitemapindex', 'sitemap')
    for name in SITEMAPS[1:]:
        if index[origin + '/' + name] != 1:
            raise ValueError(f'Market sitemap missing or duplicated in sitemap index: {name}')
    pages = _sitemap_locations(read('sitemap-pages.xml').content, 'urlset', 'url')
    korean = _sitemap_locations(read('sitemap-ko.xml').content, 'urlset', 'url')
    picked = set()
    verified = {}
    for locale in MARKETS:
        route = f'{locale}/'
        url = origin + '/' + route
        if (korean if locale == 'ko' else pages)[url] != 1:
            raise ValueError(f'Market homepage missing or duplicated in its sitemap: {url}')
        response = read(route + 'index.html', route)
        page, report = _page_and_report(response.content, origin, locale, picked)
        _check_page(page, url, response.headers)
        self_links = [href for lang, href in page.alternates if lang.casefold() == locale.casefold()]
        if page.lang != locale or self_links != [url]:
            raise ValueError(f'Market homepage language or hreflang differs: {url}')
        picked.add(report)
        response = read(report)
        report_url = origin + '/' + report
        detail = MarketPage(response.content)
        _check_page(detail, report_url, response.headers)
        if not ''.join(detail.heading).strip():
            raise ValueError(f'Missing public report heading: {report_url}')
        verified[locale] = report
    if checked.keys() != pins.keys():
        raise ValueError('Unexpected paths in market discovery receipt')
    return {'market_report_samples': verified}
