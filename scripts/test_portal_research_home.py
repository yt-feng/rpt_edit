import json
import re
import unittest
from pathlib import Path

from portal_research_home import (
    CATALOG_METADATA, PUBLISHED_LOCALE_TEMPLATES, RESEARCH_METADATA,
    catalog_home_source_for_locales, patch_home, restore_locale_home_metadata, strip_research_home,
)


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
    def test_restores_only_the_five_regressed_fields_on_core_locale_homepages(self):
        title, description, social = RESEARCH_METADATA
        # Exercise the same value in an independent entity and escaped JSON.
        graph = {**GRAPH, '@graph': [{**ORGANIZATION, 'description': social},
                                     {**WEBSITE, 'description': social}]}
        initial = LIVE.replace('Previous title', title).replace("CONTENT='Old'", f"CONTENT='{description}'")
        initial = initial.replace('<head>', '<head><meta property="og:site_name" content="Example Research">', 1)
        initial = initial.replace('property="og:title" content="old"', f'property="og:title" content="{title}"')
        initial = initial.replace('content="old" property="og:description"', f'content="{social}" property="og:description"')
        initial = SCHEMA.sub(lambda m: m[0].replace(m[1], json.dumps(graph, indent=2)) if 'WebSite' in m[1] else m[0], initial)
        for locale, templates in PUBLISHED_LOCALE_TEMPLATES.items():
            with self.subTest(locale=locale):
                old_title, old_desc, old_social = (value.format(site_name='Example Research') for value in templates)
                expected = initial.replace(title, old_title).replace(description, old_desc).replace(social, old_social)
                marker = json.dumps(social)
                start = expected.rindex(marker)
                expected = expected[:start] + json.dumps(old_social, ensure_ascii=False) + expected[start + len(marker):]
                self.assertEqual(restore_locale_home_metadata(initial, locale), expected)
                self.assertEqual(restore_locale_home_metadata(expected, locale), expected)
                mixed = initial.replace('>'+title+'<', '>Curated title<')
                self.assertIn('>Curated title<', restore_locale_home_metadata(mixed, locale))
                self.assertEqual(restore_locale_home_metadata(LIVE, locale), LIVE)
        no_brand = initial.replace('property="og:site_name"', 'property="unused"')
        with self.assertRaisesRegex(ValueError, 'site name'):
            restore_locale_home_metadata(no_brand, 'ja')
        json_brand = no_brand.replace('"@type": [', '"name": "New & Public", "@type": [', 1)
        restored = restore_locale_home_metadata(json_brand, 'ja')
        self.assertIn('New &amp; Public | ', restored)
        self.assertTrue(json.loads(SCHEMA.search(restored)[1])['@graph'][1]['description'].startswith('New & Public'))
        for locale in ('en', 'fr', 'zh-Hant', 'zh-Hans'):
            self.assertEqual(restore_locale_home_metadata(initial, locale), initial)

    def test_locale_translation_uses_catalog_source_and_preserves_live_titles(self):
        title, description, social = RESEARCH_METADATA
        source = LIVE.replace('Previous title', title).replace("CONTENT='Old'", f"CONTENT='{description}'")
        source = source.replace('Historic description', social)
        source = source.replace(BODY, '<!-- guest-research-home:start -->AI shell<!-- guest-research-home:end -->' + BODY)
        actual = catalog_home_source_for_locales(source)
        self.assertIn(BODY, actual)
        self.assertNotIn('AI shell', actual)
        self.assertIn('>' + CATALOG_METADATA[0] + '<', actual)
        self.assertIn("CONTENT='" + CATALOG_METADATA[1] + "'", actual)
        self.assertEqual(json.loads(SCHEMA.search(actual)[1])['@graph'][0]['description'], CATALOG_METADATA[2])
        self.assertEqual(catalog_home_source_for_locales(actual), actual)

    def test_new_research_template_supplies_historical_keys_to_core_locales(self):
        catalog = catalog_home_source_for_locales(SOURCE)
        title, description, social = CATALOG_METADATA
        self.assertIn(f'<title>{title}</title>', catalog)
        self.assertIn(f'<meta property="og:title" content="{title}">', catalog)
        self.assertIn(f'<meta name="description" content="{description}">', catalog)
        self.assertIn(f'<meta property="og:description" content="{social}">', catalog)
        self.assertEqual(json.loads(SCHEMA.search(catalog)[1])['description'], social)
        revised = SOURCE.replace(RESEARCH_METADATA[1], 'A new editorial description')
        self.assertIn('content="A new editorial description"', catalog_home_source_for_locales(revised))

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
