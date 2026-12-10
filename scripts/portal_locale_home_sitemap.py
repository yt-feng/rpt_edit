"""Add approved public language landing URLs to the existing pages sitemap."""
from html.parser import HTMLParser
from pathlib import Path
import re
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET
from xml.parsers import expat
from xml.sax.saxutils import escape


LOCALE_HOMES = ('es', 'fr', 'zh-Hant')
SITEMAP_NS = '{http://www.sitemaps.org/schemas/sitemap/0.9}'


class _HomeHead(HTMLParser):
    def __init__(self):
        super().__init__()
        self.languages = []
        self.canonicals = []
        self.noindex = False
        self.in_head = False

    def handle_starttag(self, tag, attrs):
        values = {k: v or '' for k, v in attrs}
        if tag == 'html':
            self.languages.append(values.get('lang', '').lower())
        elif tag == 'head':
            self.in_head = True
        elif self.in_head:
            if tag == 'link' and 'canonical' in values.get('rel', '').lower().split():
                self.canonicals.append(values.get('href'))
            if tag == 'meta':
                if values.get('http-equiv', '').lower() == 'refresh':
                    self.noindex = True
                if values.get('name', '').lower() in ('robots', 'googlebot', 'bingbot'):
                    rules = re.split(r'[,\s]+', values.get('content', '').lower())
                    self.noindex |= 'noindex' in rules or 'none' in rules

    def handle_endtag(self, tag):
        if tag == 'head':
            self.in_head = False


def add_locale_homepages(sitemap: bytes, homepages: dict[str, bytes], *, origin: str) -> bytes:
    """Preserve existing sitemap bytes. Only candidates admitted by the caller may be listed."""
    origin = origin.rstrip('/')
    site = urlsplit(origin)
    if site.scheme != 'https' or not site.hostname or site.username or site.password or site.path or site.query or site.fragment:
        raise ValueError('Locale homepage sitemap requires an HTTPS site origin')

    root = ET.fromstring(sitemap)
    if root.tag != SITEMAP_NS + 'urlset':
        raise ValueError('Pages sitemap must be a URL set')
    locations = [(node.text or '').strip() for node in root.findall(f'{SITEMAP_NS}url/{SITEMAP_NS}loc')]
    additions = []
    for locale in LOCALE_HOMES:
        if locale not in homepages:
            continue
        canonical = f'{origin}/{locale}/'
        parser = _HomeHead()
        page = homepages[locale]
        end = re.search(rb'</head\s*>', page, re.I)
        if not end:
            raise ValueError(f'Locale homepage has no complete head: {locale}')
        parser.feed(page[:end.end()].decode('utf-8'))
        parser.close()
        if parser.languages != [locale.lower()] or parser.canonicals != [canonical] or parser.noindex:
            raise ValueError(f'Locale homepage is not indexable and self-canonical: {locale}')
        if locations.count(canonical) > 1:
            raise ValueError(f'Locale homepage appears more than once in the pages sitemap: {locale}')
        if canonical not in locations:
            additions.append(canonical)
    if not additions:
        return sitemap

    # Locate the root closing tag in the original bytes, retaining XML prefixes,
    # unrelated metadata, comments, whitespace and any trailing processing instruction.
    parser = expat.ParserCreate()
    root_name = ''
    end_at = 0
    def end_element(tag):
        nonlocal root_name, end_at
        root_name, end_at = tag, parser.CurrentByteIndex
    parser.EndElementHandler = end_element
    parser.Parse(sitemap, True)
    prefix = root_name[:-len('urlset')]
    rows = ''.join(f'  <{prefix}url><{prefix}loc>{escape(url)}</{prefix}loc></{prefix}url>\n'
                   for url in additions).encode()
    if not sitemap.startswith(b'</', end_at):
        # Expat versions report an empty element at its start or just after "/>".
        empty = re.match(rb"""<[\w:.-]+(?:[^"'<>]|"[^"]*"|'[^']*')*/>""", sitemap[end_at:])
        if empty:
            end_at += empty.end()
        if sitemap[end_at - 2:end_at] != b'/>':
            raise ValueError('Cannot locate the pages sitemap closing tag')
        return sitemap[:end_at - 2] + b'>\n' + rows + f'</{root_name}>'.encode() + sitemap[end_at:]
    return sitemap[:end_at] + rows + sitemap[end_at:]


def plan_locale_home_sitemap(root: Path, planned: dict[str, bytes], approved, *, origin: str):
    """Run after locale home generation and before the existing staged writes."""
    homes = {locale: planned[f'{locale}/index.html'] for locale in LOCALE_HOMES if locale in approved}
    if not homes:
        return
    path = root / 'sitemap-pages.xml'
    # The standalone assembler also supports partial, non-release preview trees.
    if not path.exists() and not (root / 'sitemap.xml').exists():
        return
    if path.is_symlink() or not path.is_file():
        raise ValueError('Pages sitemap is missing from the inactive release or is a symlink')
    previous = path.read_bytes()
    current = add_locale_homepages(previous, homes, origin=origin)
    if current != previous:
        planned[path.name] = current
