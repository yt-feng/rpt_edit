"""Build the public research landing using the released institution directories."""
from html import escape, unescape
from html.parser import HTMLParser
import json
import re
from typing import Any


# Stable public entities used by report detail pages, crawlable collection
# pages, sitemaps and machine-readable discovery files.  Alias matching is
# deliberately centralized so variants such as GS / Goldman Sachs / 高盛 never
# split into competing index pages.
INSTITUTION_HUBS: tuple[dict[str, Any], ...] = (
    {
        "slug": "goldman-sachs",
        "name": "Goldman Sachs",
        "name_zh": "高盛",
        "aliases": ("Goldman Sachs", "Goldman", "高盛", "GS"),
    },
    {
        "slug": "morgan-stanley",
        "name": "Morgan Stanley",
        "name_zh": "摩根士丹利",
        "aliases": ("Morgan Stanley", "摩根士丹利", "MS"),
    },
    {
        "slug": "ubs",
        "name": "UBS",
        "name_zh": "瑞银",
        "aliases": ("UBS", "瑞银", "Union Bank of Switzerland"),
    },
    {
        "slug": "jpmorgan",
        "name": "JPMorgan",
        "name_zh": "摩根大通",
        "aliases": ("JPMorgan", "JP Morgan", "J P Morgan", "摩根大通", "JPM"),
    },
    {
        "slug": "bernstein",
        "name": "Bernstein Research",
        "name_zh": "伯恩斯坦",
        "aliases": ("Bernstein Research", "Bernstein", "Sanford C. Bernstein", "伯恩斯坦"),
    },
    {
        "slug": "nomura",
        "name": "Nomura",
        "name_zh": "野村",
        "aliases": ("Nomura", "Nomura Securities", "野村", "野村证券", "NOM"),
    },
    {
        "slug": "citi",
        "name": "Citi",
        "name_zh": "花旗",
        "aliases": ("Citi", "Citigroup", "Citi Research", "花旗", "花旗银行"),
    },
    {
        "slug": "bank-of-america",
        "name": "Bank of America",
        "name_zh": "美银",
        "aliases": ("Bank of America", "Bank of America Merrill Lynch", "BofA", "BAML", "美银", "美银美林"),
    },
    {
        "slug": "deutsche-bank",
        "name": "Deutsche Bank",
        "name_zh": "德意志银行",
        "aliases": ("Deutsche Bank", "Deutsche", "德意志银行", "德银", "DB"),
    },
    {
        "slug": "barclays",
        "name": "Barclays",
        "name_zh": "巴克莱",
        "aliases": ("Barclays", "Barclays Research", "巴克莱", "巴克莱银行", "BARC"),
    },
    {
        "slug": "jefferies",
        "name": "Jefferies",
        "name_zh": "杰富瑞",
        "aliases": ("Jefferies", "Jefferies Research", "杰富瑞", "JEF"),
    },
    {
        "slug": "hsbc",
        "name": "HSBC",
        "name_zh": "汇丰",
        "aliases": ("HSBC", "HSBC Global Research", "汇丰", "汇丰银行"),
    },
)

FOOTER = re.compile(r'<!-- research-institutions:start -->(.*?)<!-- research-institutions:end -->', re.S)
INSTITUTION_PATH = re.compile(r'reports/institutions/([a-z0-9-]+)/index\.html')
INSTITUTION_LINK = re.compile(r'href="/reports/institutions/([a-z0-9-]+)/"')


def institution_slugs(files):
    """Read just the canonical hub indexes, omitting pagination, topics and locale mirrors."""
    return {match[1] for path in files if (match := INSTITUTION_PATH.fullmatch(str(path)))}


def institution_footer(slugs, locale):
    active = set(slugs)
    known = {item['slug'] for item in INSTITUTION_HUBS}
    if active - known:
        raise ValueError('Public institution index has no registered name: ' + ', '.join(sorted(active - known)))
    links = []
    for item in INSTITUTION_HUBS:
        slug = item['slug']
        if slug not in active:
            continue
        if locale == 'en':
            name = item['name']
        else:
            name = f"{item['name_zh']}研报（{item['name']}）"
        links.append(f'<a href="/reports/institutions/{slug}/">{escape(name)}</a>')
    if not links:
        return ''
    title = {'zh': '机构研究目录', 'en': 'Research by institution'}[locale]
    all_label = {'zh': '全部机构', 'en': 'All institutions'}[locale]
    links.append(f'<a href="/reports/topics.html">{all_label}</a>')
    return (f'<nav class="guest-institutions" aria-label="{title}"><span>{title}</span>'
            '<div>' + ' '.join(links) + '</div></nav>')


def patch_institution_footer(html, slugs, locale='zh'):
    if not FOOTER.search(html):
        return html
    if len(FOOTER.findall(html)) != 1:
        raise ValueError('Ambiguous public institution links')
    return FOOTER.sub(lambda _: '<!-- research-institutions:start -->' + institution_footer(slugs, locale)
                      + '<!-- research-institutions:end -->', html, count=1)


ENGLISH = dict(title='AI Research', brand='KC桌面', heading='AI Research', menu='Menu',
               home='/en/', catalog='/en/?view=commentary', collection='English commentary',
               description='Ask about a company, industry or market. Compare the evidence and follow the sources.',
               access='AI Research is available only to members with active sitewide report access.',
               label='Research question', placeholder='What would you like to research?', limit='Up to 600 characters',
               submit='Start research', example='Data center electricity demand',
               prompt='How is electricity demand from AI data centers changing, and what evidence supports different forecasts?',
               login='Sign in', register='Register', account='My account', apply='Apply for membership',
               pending='Opening your workspace…', terms='Terms', privacy='Privacy')


def localized_guest_markup(locale, slugs):
    c = ENGLISH
    return f'''<p id="guestHomePending" role="status">{c['pending']}</p>
<div id="guestResearchHome" lang="{locale}"><header class="guest-home-bar"><div class="guest-home-brand">
<details class="guest-home-drawer" id="guestHomeDrawer"><summary><span class="guest-menu-icon" aria-hidden="true"></span>{c['menu']}</summary>
<div class="guest-menu-panel"><nav aria-label="{c['menu']}"><a href="{c['home']}" aria-current="page">{c['heading']}</a>
<a href="{c['catalog']}">{c['collection']}</a><a href="/?request=membership" data-membership-request-open="membership">{c['apply']}</a></nav></div></details>
<a class="guest-wordmark" href="{c['home']}"><img src="/assets/app-mark.svg" width="29" height="29" alt="">{c['brand']}</a></div>
<div class="guest-account-actions"><button type="button" data-auth-open="login" data-auth-placement="navigation" data-guest-only>{c['login']}</button>
<button type="button" class="guest-account-primary" data-auth-open="register" data-auth-placement="navigation" data-guest-only>{c['register']}</button>
<button type="button" class="guest-account-primary" data-auth-open="login" data-auth-placement="navigation" data-member-only hidden>{c['account']}</button></div></header>
<div class="guest-research-main" role="main" aria-label="{c['heading']}"><div class="guest-research-heading"><h1>{c['heading']}</h1><p>{c['description']}</p></div>
<section aria-label="{c['label']}"><p class="research-access-note" data-research-access-note>{c['access']}</p>
<form class="guest-composer" id="homeChatForm" data-research-result-journey="{locale}" action="/research.html" method="get">
<label for="homeChatInput">{c['label']}</label><textarea id="homeChatInput" name="q" required minlength="2" maxlength="600" rows="3" placeholder="{c['placeholder']}"></textarea>
<div class="guest-composer-actions"><span>{c['limit']}</span><button type="submit">{c['submit']}</button></div></form>
<div id="homeChatStatus" class="status-line" role="status" aria-live="polite"></div>
<div class="guest-prompts"><button type="button" data-research-prompt="{c['prompt']}">{c['example']}</button></div>
<div id="homeChatMessages" class="report-chat-messages"></div><div id="homeChatRecommendations" class="report-chat-recommendations"></div></section></div>
{institution_footer(slugs, locale)}
<footer class="guest-home-footer"><a href="/terms.html">{c['terms']}</a> · <a href="/privacy.html">{c['privacy']}</a></footer></div>'''


class _SocialMetadata(HTMLParser):
    """Collect page previews without matching HTML-looking text inside scripts."""

    def __init__(self, html):
        super().__init__(convert_charrefs=False)
        self.offsets = [0, *(m.end() for m in re.finditer('\n', html))]
        self.spans = []
        self.twitter = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag != 'meta':
            return
        attr = dict(attrs)
        field = (attr.get('property') or attr.get('name') or '').lower()
        if field in {'og:title', 'og:description', 'twitter:title', 'twitter:description', 'description'}:
            row, column = self.getpos()
            start = self.offsets[row - 1] + column
            self.spans.append((start, start + len(self.get_starttag_text())))
            if field.startswith('twitter:'):
                self.twitter.add(field)


def _localize_head(html, title, description):
    head, end, body = html.partition('</head>')
    metadata = _SocialMetadata(head)
    for start, stop in reversed(metadata.spans):
        head = head[:start] + head[stop:]
    fields = [('name', 'description', description), ('property', 'og:title', title),
              ('property', 'og:description', description)]
    for key in sorted(metadata.twitter):
        fields.append(('name', key, title if key.endswith(':title') else description))
    tags = ''.join(f'<meta {attr}="{name}" content="{escape(value, quote=True)}">' for attr, name, value in fields)
    head = re.sub(r'<title>[^<]*</title>', lambda _: '<title>' + escape(title) + '</title>' + tags, head, count=1)
    def collection(match):
        schema = json.loads(match[2])
        if not isinstance(schema, dict) or schema.get('@type') != 'CollectionPage':
            return match[0]
        schema['headline' if 'headline' in schema else 'name'] = title
        if 'description' in schema:
            schema['description'] = description
        raw = json.dumps(schema, ensure_ascii=False, separators=(',', ':')).replace('<', r'\u003c')
        return match[1] + raw + match[3]
    head = re.sub(r'(<script type="application/ld\+json">)(.*?)(</script>)', collection, head, flags=re.S)
    return head + end + body


def localize_home(html: str, research_root: str, locale: str) -> str:
    """Project only whitelisted root asset versions/hub slugs onto the admitted locale collection."""
    match = FOOTER.search(research_root)
    if locale != 'en' or not match:
        return html
    c = ENGLISH
    assets = {}
    for name in ('home-mode.js', 'guest-research-home.css'):
        pattern = r'(?:src|href)="(?:/)?assets/' + re.escape(name) + r'\?v=([a-zA-Z0-9_-]{1,80})"'
        versions = re.findall(pattern, research_root)
        if len(versions) != 1:
            raise ValueError(f'Missing or ambiguous primary research asset {name}')
        assets[name] = '/assets/' + name + '?v=' + versions[0]
    old = re.search(r'<title>([^<]*)</title>', html)
    if not old:
        raise ValueError('Locale collection has no document title')
    prior = re.search(r'<!-- localized-research-head:start -->.*?data-catalog-title="([^"]*)"', html, re.S)
    catalog_title = unescape(prior[1] if prior else old[1])
    for part in ('head', 'body'):
        html = re.sub(f'<!-- localized-research-{part}:start -->.*?<!-- localized-research-{part}:end -->', '', html, flags=re.S)
    html = _localize_head(html, c['title'], c['description'])
    head = (f'<link rel="stylesheet" href="{assets["guest-research-home.css"]}">'
            f'<script src="{assets["home-mode.js"]}" data-catalog-title="{escape(catalog_title, quote=True)}"></script>')
    html = html.replace('</head>', '<!-- localized-research-head:start -->' + head + '<!-- localized-research-head:end --></head>', 1)
    guest = localized_guest_markup(locale, INSTITUTION_LINK.findall(match[1]))
    return re.sub(r'(<body\b[^>]*>)', lambda m: m[1] + '<!-- localized-research-body:start -->' + guest
                  + '<!-- localized-research-body:end -->', html, count=1)
