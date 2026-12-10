import unittest
import xml.etree.ElementTree as ET

from portal_locale_home_sitemap import LOCALE_HOMES, SITEMAP_NS, add_locale_homepages


ORIGIN = 'https://example.test'
BASE = (b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<sm:urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        b'  <sm:url><sm:loc>https://example.test/</sm:loc><sm:lastmod>2026-10-12</sm:lastmod></sm:url>\n'
        b'  <!-- preserve existing public discovery metadata -->\n'
        b'</sm:urlset>\n<?audit keep?>\n')


def page(locale, extra=''):
    return (f'<html lang="{locale}"><head><meta name="robots" content="index,follow">'
            f'<link rel="canonical" href="{ORIGIN}/{locale}/">{extra}</head><body>Collection</body></html>').encode()


class LocaleSitemapTests(unittest.TestCase):
    def test_append_admitted_canonicals_once_without_reformatting_or_inventing_lastmod(self):
        pages = {code: page(code) for code in (*LOCALE_HOMES, 'ko', 'es-MX', 'bg')}
        current = add_locale_homepages(BASE, pages, origin=ORIGIN)
        expected = ''.join(f'  <sm:url><sm:loc>{ORIGIN}/{code}/</sm:loc></sm:url>\n' for code in LOCALE_HOMES).encode()
        self.assertEqual(current, BASE.replace(b'</sm:urlset>', expected + b'</sm:urlset>'))
        self.assertEqual(add_locale_homepages(current, pages, origin=ORIGIN), current)
        self.assertEqual(add_locale_homepages(BASE, {'ko': page('ko')}, origin=ORIGIN), BASE)

    def test_explicit_and_self_closing_roots_remain_well_formed(self):
        forms = [
            b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"/>',
            b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url/></urlset>',
        ]
        for xml in forms:
            updated = add_locale_homepages(xml, {'es': page('es')}, origin=ORIGIN)
            locations = ET.fromstring(updated).findall(f'{SITEMAP_NS}url/{SITEMAP_NS}loc')
            self.assertEqual([loc.text for loc in locations], [ORIGIN+'/es/'])

    def test_canonical_language_redirect_and_robot_directives_are_checked_before_any_edit(self):
        invalid = [page('fr'), page('es').replace(b'lang="es"', b'lang="en"'),
                   page('es', '<link rel="canonical" href="https://example.test/es/">'),
                   page('es', '<meta http-equiv="refresh" content="0;url=/">'),
                   page('es', '<meta name="googlebot" content="NOINDEX,follow">'),
                   page('es', '<meta name="bingbot" content="none">')]
        for html in invalid:
            with self.subTest(html=html), self.assertRaises(ValueError):
                add_locale_homepages(BASE, {'es': html}, origin=ORIGIN)
        dup = BASE.replace(b'https://example.test/', b'https://example.test/fr/').replace(
            b'</sm:urlset>', b'<sm:url><sm:loc> https://example.test/fr/ </sm:loc></sm:url></sm:urlset>')
        with self.assertRaisesRegex(ValueError, 'more than once'):
            add_locale_homepages(dup, {'fr': page('fr')}, origin=ORIGIN)


if __name__ == '__main__':
    unittest.main()
