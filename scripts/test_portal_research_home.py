import json
import re
import unittest
from pathlib import Path

from portal_research_home import patch_home, strip_research_home


SOURCE = (Path(__file__).resolve().parents[1] / 'portal_suite/site_src/index.html').read_text(encoding='utf-8')
SCHEMA = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
LIVE_SITE = 'https://live.example.com/'
WEBSITE = {
    '@id': LIVE_SITE + '#website', '@type': ['WebSite'], 'description': 'Historic description',
    'inLanguage': ['zh-Hans', 'en'], 'publisher': {'@id': LIVE_SITE + '#organization'},
    'potentialAction': {'@type': 'SearchAction', 'target': LIVE_SITE + '?q={search_term_string}'},
}
ORGANIZATION = {'@type': 'Organization', '@id': LIVE_SITE + '#organization', 'description': 'Organization keeps this.'}
GRAPH = {'@context': 'https://schema.org', '@graph': [WEBSITE, ORGANIZATION]}
BODY = '<main><a href="/reports/published.html">Published report</a></main><footer>Partner links</footer>'
LIVE = f'''<!doctype html><html lang='zh-Hans'><head>
<link rel="canonical" href="{LIVE_SITE}"><link rel="alternate" hreflang="ja" href="{LIVE_SITE}ja/">
<title data-source="live">Previous title</title><META data-v="keep" CONTENT='Old' NAME='description'>
<meta property="og:title" content="old"><meta data-other='content="unused"' content="old" property="og:description">
<script type="application/ld+json">{json.dumps(GRAPH, ensure_ascii=False)}</script>
<script type="application/ld+json">{{"@type":"BreadcrumbList","description":"Breadcrumb unchanged"}}</script>
</head><body data-active-release='current'>{BODY}</body></html>'''


class ResearchHomePatchTests(unittest.TestCase):
    def test_preserves_active_page_entities_navigation_and_runtime(self):
        new = patch_home(LIVE, SOURCE)
        web_description = json.loads(SCHEMA.search(SOURCE)[1])['description']
        self.assertEqual(json.loads(SCHEMA.search(new)[1]), {
            **GRAPH, '@graph': [{**WEBSITE, 'description': web_description}, ORGANIZATION],
        })
        self.assertIn('"description":"Breadcrumb unchanged"', new)
        self.assertIn('<html lang=\'zh-Hans\'><head>', new)
        self.assertIn(f'<link rel="canonical" href="{LIVE_SITE}"><link rel="alternate" hreflang="ja" href="{LIVE_SITE}ja/">', new)
        self.assertIn('<title data-source="live">' + re.search(r'<title>(.*?)</title>', SOURCE)[1] + '</title>', new)
        self.assertIn('<META data-v="keep" CONTENT="' + re.search(r'<meta name="description" content="(.*?)">', SOURCE)[1], new)
        self.assertIn('<meta data-other=\'content="unused"\'', new)
        self.assertIn(BODY, new)
        self.assertNotIn('portal.example.invalid', new)
        self.assertIn('<!-- guest-research-head:end --></head><body data-active-release=\'current\'><!-- guest-research-home:start -->', new)
        self.assertEqual(patch_home(new, SOURCE), new)
        self.assertEqual(patch_home(SOURCE, SOURCE), SOURCE)

    def test_replaces_present_blocks_in_place_and_strips_only_marker_spans(self):
        new = patch_home(LIVE, SOURCE)
        stale = new.replace('assets/home-mode.js?v=home-v1', '/obsolete.js').replace('id="guestResearchHome"', 'id="old-home"')
        self.assertEqual(patch_home(stale, SOURCE), new)
        modified = new.replace('<!-- guest-research-home:end -->', '<!-- guest-research-home:end --><!-- preserve -->')
        self.assertIn('<!-- preserve -->' + BODY, strip_research_home(modified))
        self.assertEqual(strip_research_home(LIVE), LIVE)
        self.assertNotIn('guest-research-', strip_research_home(new))
        partial = re.sub(r'<!-- guest-research-head:start -->.*?<!-- guest-research-head:end -->', '', new, flags=re.S)
        self.assertEqual(patch_home(partial, SOURCE), new)

    def test_roundtrips_html_metacharacters_and_safe_json_ld(self):
        text = '</ScRiPt><img src=x> & "quotes"\u2028next\u2029line'
        safe = json.dumps(text, ensure_ascii=False).replace('<', '\\u003c')
        source = SCHEMA.sub(lambda _: '<script type="application/ld+json">{"@type":"WebSite","description":' + safe + '}</script>', SOURCE)
        source = re.sub(r'(<meta name="description" content=")[^"]+', r'\g<1>A &amp; B &quot;C&quot;', source)
        new = patch_home(LIVE, source)
        serialized = SCHEMA.search(new)[1]
        self.assertEqual(json.loads(serialized)['@graph'][0]['description'], text)
        self.assertNotRegex(serialized, '[<>&\u2028\u2029]')
        self.assertIn('CONTENT="A &amp; B &quot;C&quot;"', new)
        self.assertEqual(patch_home(new, source), new)

    def test_rejects_ambiguous_metadata_or_blocks_and_does_not_drop_live_content(self):
        for active in [LIVE.replace('</body>', '<!-- guest-research-home:end --></body>'),
                       LIVE.replace('</head>', '<title>Duplicate</title></head>'),
                       LIVE.replace('"WebSite"', '"WebPage"')]:
            with self.subTest(active=active[:100]), self.assertRaises(ValueError):
                patch_home(active, SOURCE)
        with self.assertRaises(ValueError):
            patch_home(LIVE, SOURCE.replace('<!-- guest-research-head:end -->', ''))
        with self.assertRaises(ValueError):
            strip_research_home('<!-- guest-research-home:start -->')


if __name__ == '__main__':
    unittest.main()
