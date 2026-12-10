"""Apply the research landing view without rebuilding an active home page."""

import json
import re
from html import escape, unescape
from html.parser import HTMLParser


BLOCKS = ('head', 'home')
META = {'description', 'og:title', 'og:description'}
ATTR = re.compile(r'''([^\s=/>]+)(?:\s*=\s*("[^"]*"|'[^']*'|[^\s>]+))?''')


# Each group contains the title, search description, and social/WebSite description.
# The pre-research release archived candidate/{ja,ko,ar}/index.html in run 48318914236.
RESEARCH_METADATA = (
    'KC桌面 | AI 研究 · 中文金融研报检索与报告索引',
    '在 KC桌面用 AI 研究公司、行业和宏观问题，比较公开资料中的观点、数据和来源。中文金融研报检索与报告索引覆盖投行研报、公司研究、财报、招股书和国际智库。',
    'KC桌面提供基于公开资料的 AI 研究和中文金融研报检索，可围绕公司、行业及宏观问题比较数据、观点和来源。',
)
RESEARCH_LANDING_TITLE = 'KC桌面 | AI 研究'
CATALOG_METADATA = (
    'KC桌面 | 中文金融研报检索与报告索引',
    'KC桌面面向全球中文用户提供金融研报检索与报告索引，覆盖投行研报、宏观策略、行业分析、公司研究、财报、招股书、国际智库和市场观点。',
    'KC桌面中文金融研报检索与报告索引，覆盖宏观策略、行业分析、公司研究、财报、招股书、国际智库和市场观点。',
)
PUBLISHED_LOCALE_TEMPLATES = {
    'ja': (
        '{site_name} | 中国語金融調査レポート検索とレポート索引',
        '{site_name}は世界中の中国語ユーザー向けに金融リサーチレポートの検索とレポート索引を提供し、投資銀行レポート、マクロ戦略、業界分析、企業調査、財務諸表、目論見書、国際シンクタンク、市場見解をカバーしています。',
        '{site_name}中文金融研報検索とレポート索引。マクロ戦略、業界分析、企業調査、財務報告、目論見書、国際シンクタンク、市場見解をカバー。',
    ),
    'ko': (
        '{site_name} | 중국어 금융 리서치 검색 및 보고서 인덱스',
        '{site_name}는 전 세계 중국어 사용자에게 금융 리서치 보고서 검색 및 보고서 인덱스를 제공하며, 투자은행 리서치 보고서, 매크로 전략, 업종 분석, 기업 연구, 재무제표, IPO 투자설명서, 국제 싱크탱크 및 시장 관점을 포괄합니다.',
        '{site_name} 중국어 금융 리서치 검색 및 보고서 인덱스로, 매크로 전략, 산업 분석, 기업 연구, 실적, 투자설명서, 국제 싱크탱크 및 시장 관점을 포괄합니다.',
    ),
    'ar': (
        '{site_name} | البحث في التقارير المالية الصينية وفهرس التقارير',
        '{site_name}تقدم خدمة البحث عن التقارير المالية وفهرستها للمستخدمين الناطقين باللغة الصينية في جميع أنحاء العالم، وتشمل تقارير البنوك الاستثمارية، والاستراتيجيات الكلية، والتحليلات القطاعية، والأبحاث الخاصة بالشركات، والتقارير المالية، ونشرات الاكتتاب، ومراكز الفكر الدولية، وآراء السوق.',
        '{site_name}أداة البحث عن التقارير المالية الصينية وفهرس التقارير، والتي تغطي الاستراتيجيات الكلية، والتحليلات القطاعية، والأبحاث الخاصة بالشركات، والتقارير المالية، ونشرات الاكتتاب، ومراكز الفكر الدولية، وآراء السوق.',
    ),
}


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

    def __init__(self, html, *, require_all_fields=True):
        super().__init__(convert_charrefs=False)
        self.lines = [0] + [m.end() for m in re.finditer('\n', html)]
        self.head_end = self.body_start = None
        self.fields = {}
        self.site_name = None
        self.schema = []
        self.open_tag = None
        self.in_head = False
        self.feed(html)
        self.close()
        if self.head_end is None or self.body_start is None or self.head_end >= self.body_start:
            raise ValueError('Missing or misordered home head/body boundaries')
        if require_all_fields and self.fields.keys() != META | {'title'}:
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
                if key == 'og:site_name':
                    self.site_name = values.get('content')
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


def _website(html, head, *, required=True):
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
    if not found and not required:
        return None
    if len(found) != 1:
        raise ValueError('Expected exactly one home WebSite entity')
    return found[0]


def _metadata_fields(values):
    title, description, social = values
    return {'title': title, 'og:title': title, 'description': description, 'og:description': social}


def _json_for_script(value):
    encoded = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    for char in ('<', '>', '&', '\u2028', '\u2029'):
        encoded = encoded.replace(char, f'\\u{ord(char):04x}')
    return encoded


def _restore_metadata(html, published, *, landing_title=False):
    """Replace only values left by the research launch, leaving all other bytes intact."""
    head = _Head(html, require_all_fields=False)
    record = _website(html, head, required=False)
    site_name = head.site_name or (record[3].get('name') if record else None)
    original = _metadata_fields(published)
    research = _metadata_fields(RESEARCH_METADATA)

    def published_value(key):
        value = original[key]
        if '{site_name}' in value and not (isinstance(site_name, str) and site_name.strip()):
            raise ValueError('Missing published homepage site name for localized metadata')
        return value.format(site_name=site_name)

    edits = []
    for key, (start, end) in head.fields.items():
        raw = html[start:end]
        quoted = key != 'title' and raw.startswith(('"', "'"))
        value = unescape(raw[1:-1] if quoted else raw)
        known_landing_title = landing_title and key in ('title', 'og:title') and value == RESEARCH_LANDING_TITLE
        if value != research[key] and not known_landing_title:
            continue
        if key == 'title':
            replacement = escape(published_value(key), quote=False)
        else:
            quote = raw[0] if quoted else '"'
            replacement = quote + escape(published_value(key), quote=True) + quote
        edits.append((start, end, replacement))

    if record:
        start, end, document, website = record
        expected = research['og:description']
        if website.get('description') == expected:
            # The same string may appear in a different entity. Validate the
            # candidate edit against the intended WebSite node without rewriting
            # unrelated formatting, escaped URLs, or other structured data.
            website['description'] = published_value('og:description')
            encoded = _json_for_script(website['description'])
            raw = html[start:end]
            for token in re.finditer(r'"(?:[^"\\]|\\.)*"', raw):
                if json.loads(token[0]) != expected:
                    continue
                if json.loads(raw[:token.start()] + encoded + raw[token.end():]) == document:
                    edits.append((start + token.start(), start + token.end(), encoded))
                    break
            else:
                raise ValueError('Cannot isolate the homepage WebSite description')
    return _replace_spans(html, edits)


def restore_locale_home_metadata(active_html: str, locale: str) -> str:
    """Restore the verified public catalog metadata for an affected core locale."""
    if locale not in PUBLISHED_LOCALE_TEMPLATES:
        return active_html
    return _restore_metadata(active_html, PUBLISHED_LOCALE_TEMPLATES[locale])


def catalog_home_source_for_locales(source_html: str) -> str:
    """Give locale translation its original catalog source strings and cache keys."""
    return _restore_metadata(strip_research_home(source_html), CATALOG_METADATA, landing_title=True)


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
        edits.append((start, end, _json_for_script(document)))
    return _replace_spans(active_html, edits)
