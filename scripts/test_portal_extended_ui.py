"""Presentation regressions; synthetic text is not a translation assessment."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from portal_extended_locales import COPY, ORIGIN, ExpansionError, render_document, select_locales
from portal_extended_ui import UI_VERSION, PUBLIC_ASSET_NAMES, page_parts, standard_detail, standard_homepage, ui_assets, public_asset_hashes
from portal_extended_ui import reference_groups, reference_key
from portal_lazy_assets import fingerprint_reader_loaders
from audit_portal_extended_live import check_page
from portal_research_home import strip_research_home

URL = ORIGIN + '/blog/20260930-layout.html'


def fixture(locale='fr', title='Layout & markup <test>'):
    doc = {'url': URL, 'source_language': 'zh-Hans', 'links': [], 'datePublished': '2026-09-30'}
    translated = {'title': title, 'description': 'A public summary, 22% and $100.', 'copy': COPY,
                  'blocks': [{'tag': 'h2', 'text': 'Section'}, {'tag': 'p', 'text': 'Exact accepted text: 22%, $100, 2026-09-30.'},
                             {'tag': 'tr', 'text': 'A | 100 | 22%'}, {'tag': 'li', 'text': '<script>alert(1)</script>'}], 'links': []}
    return render_document(doc, translated, locale, {URL}).replace('noindex,follow', 'index,follow').encode()


class OptionalReferencesTests(unittest.TestCase):
    def setUp(self):
        suffix = fixture().decode().split('</title>')[0].rsplit(' | ', 1)[1]
        self.raw = fixture('fr', 'A & B | ' + suffix)
        self.key = reference_key(page_parts(self.raw, 'fr', URL))
        self.target = '/reports/' + 'a' * 24 + '.html'
        self.index = '/fr/collection/'
        self.record = [self.target, 'A & B']
        self.directory = [self.index, 'Other entries']
        self.links = [self.record, self.directory]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.local = self.root / self.target[1:]
        self.local.parent.mkdir()

    def render(self, mapping, source=None, excluded=None):
        return standard_detail(source or self.raw, 'fr', URL, alternates={}, root=self.root, excluded=excluded,
                               references=reference_groups(json.dumps(mapping)))

    def test_optional_links_cannot_change_a_different_page_or_an_edited_story(self):
        before = standard_detail(self.raw, 'fr', URL, alternates={})
        self.assertEqual(self.render({}), before)
        self.assertEqual(self.render({'e' * 64: self.links}), before)
        for alternate in [self.raw.replace(b'A &amp; B', b'A B'), self.raw.replace(b'Exact', b'Updated')]:
            self.assertEqual(self.render({self.key: self.links}, alternate),
                             standard_detail(alternate, 'fr', URL, alternates={}))
        other = URL.replace('layout', 'sample')
        changed = self.raw.replace(URL.split('/')[-1].encode(), other.split('/')[-1].encode())
        self.assertEqual(standard_detail(changed, 'fr', other, alternates={}, references={self.key: self.links}),
                         standard_detail(changed, 'fr', other, alternates={}))
        self.assertIn(b' | ', before)

    def test_nav_is_outside_the_body_and_preserves_actions_and_metadata(self):
        self.local.write_text('public')
        before = self.render({})
        after = self.render({self.key: self.links})
        self.assertIn(b'<nav class="edition-references">', after)
        self.assertIn(b'A &amp; B</a>', after)
        for path in [self.index, self.target]:
            self.assertIn(f'href="{path}"'.encode(), after)
        self.assertEqual(after.split(b'<body')[1].split(b'<nav class="edition-references">')[0],
                         before.split(b'<body')[1].split(b'</article>')[0])
        self.assertEqual(re.sub(b'<title>.*?</title>', b'', after.split(b'<body')[0]),
                         re.sub(b'<title>.*?</title>', b'', before.split(b'<body')[0]))
        self.assertEqual(re.search(b'<title>(.*?)</title>', after)[1].count(b' | '), 1)
        check_page(after, ORIGIN + '/fr' + URL[len(ORIGIN):], 'fr', require_standard_ui=True)

    def test_bad_or_nonlocal_data_does_not_create_links(self):
        self.local.write_text('public')
        for row in ([], [3], [None], 'x', [self.directory] * 3, [self.directory] * 2, [[self.index, ' ']],
                    [[self.index, '<tag>']], [[self.index, '\n']], [[self.index, '\ud800']]):
            self.assertEqual(self.render({self.key: row}), self.render({}))
        for path in ('//elsewhere.invalid/', 'https://example.invalid/', '/fr/a?x=1/', '/fr/%2e%2e/',
                     '/fr/../', '/en/some/', '/api/action', '/user', '/fr//', '/fr/sample/#', self.target + '?x=1'):
            self.assertEqual(self.render({self.key: [[path, 'test']]}), self.render({}))
        for text in ('', '[]', '1', 'x' * 32769, '{"a" : [', '{"old":[]}',
                     '{"' + self.key + '":[],"' + self.key + '":[]}'):
            self.assertEqual(reference_groups(text), {})

    def test_missing_symlink_and_restricted_record(self):
        binding = {self.key: self.links}
        self.assertNotIn(self.target.encode(), self.render(binding))
        self.assertIn(self.index.encode(), self.render(binding))
        self.local.touch()
        self.assertNotIn(self.target.encode(), self.render(binding))
        self.local.write_text('public')
        self.assertEqual(self.render(binding, excluded={ORIGIN + self.target}), self.render({}))
        other = self.root / 'unrelated'
        other.write_text('unrelated')
        self.local.unlink()
        self.local.symlink_to(other)
        self.assertNotIn(self.target.encode(), self.render(binding))


class SharedUITests(unittest.TestCase):
    def test_traditional_and_other_extended_homes_keep_the_existing_catalog(self):
        source = (Path(__file__).resolve().parent.parent / 'portal_suite/site_src/index.html').read_text()
        catalog_source = strip_research_home(source)
        for locale in ('zh-Hant', 'fr', 'yue'):
            with self.subTest(locale=locale):
                approved = [(URL, fixture(locale))]
                home = standard_homepage(locale, approved, portal_home=source)
                self.assertEqual(home, standard_homepage(locale, approved, portal_home=catalog_source))
                self.assertIn((ORIGIN + '/' + locale + '/blog/20260930-layout.html').encode(), home)
                self.assertNotIn(b'id="guestResearchHome"', home)

    def test_full_home_reuses_actual_source_search_and_source_data_routes(self):
        source = (Path(__file__).resolve().parent.parent/'portal_suite/site_src/index.html').read_text()
        for locale in select_locales('all-supported'):
            home = standard_homepage(locale, [(URL, fixture(locale))], portal_home=source)
            text = home.decode()
            for field in ('searchInput', 'bankFilter', 'industryFilter', 'scopeFilter', 'availabilityFilter', 'pageSize', 'externalDateFilter', 'authorityInstitutionFilter'):
                self.assertIn('id="'+field+'"', text)
            self.assertIn('data-page="index" data-extended-portal="full"', text)
            self.assertIn('<base href="'+ORIGIN+'/">', text)
            self.assertEqual(text.count('id="searchInput"'), 1)
            self.assertEqual(text.count('id="results"'), 1)
            self.assertNotIn('/'+locale+'/data/', text)
            self.assertNotIn('/'+locale+'/research.html', text)
            check_page(home, ORIGIN+'/'+locale+'/', locale, require_standard_ui=True)
        with self.assertRaises(ExpansionError):
            standard_homepage('fr', [(URL, fixture())], portal_home='<main>not a portal</main>')
    def test_all_33_share_main_styles_navigation_search_and_article_format(self):
        for locale in select_locales('all-supported'):
            with self.subTest(locale=locale):
                raw = fixture(locale)
                alts = {'zh-Hans': ORIGIN+'/', locale: ORIGIN+'/'+locale+'/'}
                home = standard_homepage(locale, [(URL, raw)], alternates=alts)
                detail = standard_detail(raw, locale, URL, alternates=alts)
                for body in (home, detail):
                    text = body.decode()
                    self.assertIn('class="topbar blog-topbar"', text)
                    self.assertIn('class="legal-footer blog-footer"', text)
                    for asset in ('styles.css', 'blog.css', 'locale.css', 'extended-locales.css'):
                        self.assertIn('/assets/'+asset+'?v=', text)
                    self.assertEqual(text.count('src="/assets/analytics.js?v='), 1)
                    self.assertLess(text.index('src="/assets/analytics.js?v='), text.index('src="/assets/app.js?v='))
                    self.assertIn('id="accountGate"', text)
                    self.assertIn('data-auth-open="register"', text)
                    self.assertIn('data-extended-ui="'+UI_VERSION+'"', text)
                    self.assertNotIn('/en/', text)
                    self.assertNotIn('<style>', text)
                self.assertIn('class="search-panel"', home.decode())
                self.assertIn('class="blog-card extended-result"', home.decode())
                for control in ('Search', 'Type', 'From', 'To', 'Sort', 'Prev', 'Next', 'Clear'):
                    self.assertIn('id="extended'+control+'"', home.decode())
                self.assertIn('class="blog-article-content"', detail.decode())
                # Collection-only preview is not sufficient for production parity.
                check_page(home, ORIGIN+'/'+locale+'/', locale)
                check_page(detail, ORIGIN+'/'+locale+URL[len(ORIGIN):], locale, require_standard_ui=True)

    def test_live_gate_rejects_200_minimal_page_or_missing_asset_link(self):
        raw = fixture()
        with self.assertRaises(ExpansionError):
            check_page(standard_homepage('fr', [(URL, raw)]), ORIGIN+'/fr/', 'fr', require_standard_ui=True)
        url = ORIGIN+'/fr'+URL[len(ORIGIN):]
        with self.assertRaises(ExpansionError):
            check_page(raw, url, 'fr', require_standard_ui=True)
        detail = standard_detail(raw, 'fr', URL, alternates={})
        with self.assertRaises(ExpansionError):
            check_page(detail.replace(b'/assets/blog.css', b'/missing.css'), url, 'fr', require_standard_ui=True)

    def test_content_and_schema_are_byte_preserved_after_approval(self):
        raw = fixture()
        parts = page_parts(raw, 'fr', URL)
        detail = standard_detail(raw, 'fr', URL, alternates={}).decode()
        self.assertIn(parts['content'], detail)
        self.assertIn(parts['notice'], detail)
        schema = re.search(r'<script type="application/ld\+json">.*?</script>', raw.decode()).group()
        self.assertIn(schema, detail)
        self.assertIn('2026-09-30', detail)
        self.assertIn('&lt;script&gt;', detail)
        self.assertNotIn('<script>alert', detail)

    def test_unpublished_unknown_and_english_candidates_cannot_be_restyled(self):
        for raw, locale in ((fixture().replace(b'index,follow', b'noindex,follow'), 'fr'),
                            (fixture('fr'), 'en'), (fixture().replace(b'<main>', b'<article>'), 'fr')):
            with self.assertRaises(ExpansionError):
                standard_homepage(locale, [(URL, raw)])

    def test_homes_only_link_the_approved_collection_and_real_source_functions(self):
        home = standard_homepage('fr', [(URL, fixture())], alternates={'fr': ORIGIN+'/fr/', 'de': ORIGIN+'/de/'}).decode()
        self.assertIn('/fr/blog/20260930-layout.html', home)
        self.assertNotIn('/fr/research.html', home)
        self.assertNotIn('/fr/charts', home)
        self.assertNotIn('/fr/courses.html', home)
        self.assertNotIn('/pt/', home)
        self.assertIn(ORIGIN+'/research.html', home)
        self.assertIn(ORIGIN+'/de/', home)
        self.assertIn('"numberOfItems": 1', home)

    def test_existing_candidate_renderer_stays_minimal_for_checkpoint_replay(self):
        raw = fixture().decode()
        self.assertIn('<body><header><nav>', raw)
        self.assertNotIn(UI_VERSION, raw)
        self.assertEqual(set(ui_assets()), {'assets/extended-locales.css', 'assets/extended-locales.js'})

    def test_shared_script_urls_are_content_versioned(self):
        from portal_extended_locales import digest
        from portal_extended_ui import SITE_ASSETS
        text = standard_homepage('fr', [(URL, fixture())]).decode()
        for name in ('app.js', 'contact.js', 'analytics.js'):
            self.assertIn('/assets/'+name+'?v='+digest((SITE_ASSETS/name).read_bytes())[:12], text)

    def test_final_loader_digest_follows_leaf_only_change_on_home_and_detail(self):
        from portal_extended_locales import digest
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); assets = root/'assets'; assets.mkdir()
            for name in PUBLIC_ASSET_NAMES:
                (assets/name).write_text('Synthetic built asset: '+name)
            app = assets/'app.js'
            app.write_text('load("/assets/site-feedback.js?v=old");')
            leaf = assets/'site-feedback.js'; leaf.write_text('first feedback module')
            fingerprint_reader_loaders(root)
            before = public_asset_hashes(root)
            raw = fixture(); parts = page_parts(raw, 'fr', URL)
            first = standard_detail(raw, 'fr', URL, alternates={}, asset_hashes=before)
            leaf.write_text('updated feedback module without an app source edit')
            fingerprint_reader_loaders(root)
            after = public_asset_hashes(root)
            self.assertNotEqual(before['app.js'], after['app.js'])
            self.assertEqual(after['app.js'], digest(app.read_bytes()))
            self.assertEqual(before['analytics.js'], after['analytics.js'])
            home = standard_homepage('fr', [(URL, raw)], asset_hashes=after)
            detail = standard_detail(raw, 'fr', URL, alternates={}, asset_hashes=after)
            for page in (home, detail):
                self.assertIn(('/assets/app.js?v='+after['app.js'][:12]).encode(), page)
                self.assertNotIn(('/assets/app.js?v='+before['app.js'][:12]).encode(), page)
                self.assertIn(('/assets/analytics.js?v='+after['analytics.js'][:12]).encode(), page)
            self.assertNotEqual(first, detail)
            self.assertIn(parts['content'].encode(), detail)
            self.assertIn(parts['notice'].encode(), detail)
            schema = re.search(rb'<script type="application/ld\+json">.*?</script>', raw).group()
            self.assertIn(schema, detail)

    def test_missing_or_invalid_final_asset_identity_does_not_fall_back_to_source(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary); (root/'assets').mkdir()
            with self.assertRaisesRegex(ExpansionError, 'Final shared presentation asset'):
                public_asset_hashes(root)
        for hashes in ({}, {name: 'invalid' for name in PUBLIC_ASSET_NAMES}):
            with self.assertRaisesRegex(ExpansionError, 'asset identity'):
                standard_homepage('fr', [(URL, fixture())], asset_hashes=hashes)


if __name__ == '__main__':
    unittest.main()
