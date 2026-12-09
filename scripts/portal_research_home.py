"""Apply the research landing view without rebuilding an active home page."""

import json
import re
from html import escape, unescape
from html.parser import HTMLParser


BLOCKS = ('head', 'home')
META = {'description', 'og:title', 'og:description'}
ATTR = re.compile(r'''([^\s=/>]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?''')


def _block(html, name):
    start = f'<!-- guest-research-{name}:start -->'
    end = f'<!-- guest-research-{name}:end -->'
    if start not in html and end not in html:
        return None
    if html.count(start) != 1 or html.count(end) != 1 or html.index(start) >= html.index(end):
        raise ValueError(f'Unbalanced guest research {name} markers')
    return html.index(start), html.index(end) + len(end)


def _replace_spans(html, edits):
    right = len(html)
    for start, end, text in sorted(edits, reverse=True):
        if end > right:
            raise ValueError('Overlapping research home edits')
        html = html[:start] + text + html[end:]
        right = start
    return html


def strip_research_home(html: str) -> str:
    """Remove the two optional Chinese guest blocks, keeping all other markup."""
    if '<!-- guest-research-' not in html:
        return html
    return _replace_spans(html, [(*span, '') for name in BLOCKS if (span := _block(html, name))])


class _Head(HTMLParser):
    """Record offsets in the original HTML; never reserialize the published page."""

    def __init__(self, html):
        super().__init__(convert_charrefs=False)
        self.lines = [0] + [m.end() for m in re.finditer('\n', html)]
        self.head_end = self.body_start = None
        self.fields = {}
        self.schema = []
        self.open_tag = None
        self.in_head = False
        self.feed(html)
        self.close()
        if self.head_end is None or self.body_start is None or self.head_end >= self.body_start:
            raise ValueError('Missing or misordered home head/body boundaries')
        if self.fields.keys() != META | {'title'}:
            raise ValueError('Missing required home metadata')

    def position(self):
        row, column = self.getpos()
        return self.lines[row - 1] + column

    def field(self, key, span):
        if key in self.fields:
            raise ValueError(f'Duplicate home metadata: {key}')
        self.fields[key] = span

    def handle_starttag(self, tag, attrs):
        raw, start = self.get_starttag_text(), self.position()
        values = dict(attrs)
        if tag == 'head':
            self.in_head = True
        elif tag == 'body':
            if self.body_start is not None:
                raise ValueError('Duplicate home body')
            self.body_start = start + len(raw)
        elif self.in_head:
            if tag == 'title' or (tag == 'script' and values.get('type', '').lower() == 'application/ld+json'):
                self.open_tag = (tag, start + len(raw))
            elif tag == 'meta':
                key = (values.get('property') or values.get('name') or '').lower()
                if key in META:
                    tokens = [m for m in ATTR.finditer(raw, 5) if m[1].lower() == 'content' and m[2] is not None]
                    if len(tokens) != 1:
                        raise ValueError(f'Missing or duplicate content for {key}')
                    a, b = tokens[0].span(2)
                    self.field(key, (start + a, start + b))

    def handle_endtag(self, tag):
        if tag == 'head':
            if self.head_end is not None:
                raise ValueError('Duplicate home head')
            self.head_end = self.position()
            self.in_head = False
        elif self.open_tag and self.open_tag[0] == tag:
            span = (self.open_tag[1], self.position())
            if tag == 'title':
                self.field('title', span)
            else:
                self.schema.append(span)
            self.open_tag = None


def _website(html, head):
    found = []
    for start, end in head.schema:
        value = json.loads(html[start:end])
        nodes = value if isinstance(value, list) else [value]
        for node in nodes:
            if not isinstance(node, dict):
                continue
            for entity in [node, *node.get('@graph', [])]:
                if not isinstance(entity, dict):
                    continue
                types = entity.get('@type', [])
                if 'WebSite' in (types if isinstance(types, list) else [types]):
                    found.append((start, end, value, entity))
    if len(found) != 1:
        raise ValueError('Expected exactly one home WebSite entity')
    return found[0]


def patch_home(active_html: str, source_html: str) -> str:
    """Merge just the two blocks and their four head fields / WebSite description."""
    active, source = _Head(active_html), _Head(source_html)
    edits = []
    for name in BLOCKS:
        source_span = _block(source_html, name)
        if not source_span:
            raise ValueError(f'Missing source guest research {name} block')
        existing = _block(active_html, name)
        anchor = active.head_end if name == 'head' else active.body_start
        for span, page in [(source_span, source), (existing, active)]:
            if span and ((name == 'head' and span[1] > page.head_end) or
                         (name == 'home' and span[0] < page.body_start)):
                raise ValueError(f'Misplaced guest research {name} block')
        edits.append((*(existing or (anchor, anchor)), source_html[slice(*source_span)]))

    for key, span in active.fields.items():
        raw = source_html[slice(*source.fields[key])]
        if key == 'title':
            replacement = escape(unescape(raw), quote=False)
        else:
            value = raw[1:-1] if raw[0] in '\"\'' else raw
            replacement = '"' + escape(unescape(value), quote=True) + '"'
        edits.append((*span, replacement))

    description = _website(source_html, source)[3].get('description')
    if not isinstance(description, str) or not description.strip():
        raise ValueError('Missing source WebSite description')
    start, end, document, website = _website(active_html, active)
    if website.get('description') != description:
        website['description'] = description
        # JSON inside an HTML raw-text script must never emit a closing tag.
        encoded = json.dumps(document, ensure_ascii=False, separators=(',', ':'))
        for char in ('<', '>', '&', '\u2028', '\u2029'):
            encoded = encoded.replace(char, f'\\u{ord(char):04x}')
        edits.append((start, end, encoded))
    return _replace_spans(active_html, edits)
