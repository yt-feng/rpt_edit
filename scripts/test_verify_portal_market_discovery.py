from hashlib import sha256
from types import SimpleNamespace
import unittest

from verify_portal_market_discovery import MARKETS, SITEMAP_NS, market_discovery_pins, verify_market_discovery


ORIGIN = 'https://portal.example.invalid'


def sitemap(locations, *, index=False):
    root, tag = ('sitemapindex', 'sitemap') if index else ('urlset', 'url')
    rows = ''.join(f'<{tag}><loc>{ORIGIN}/{path}</loc></{tag}>' for path in locations)
    return f'<{root} xmlns="{SITEMAP_NS}">{rows}</{root}>'.encode()


def descriptor(body):
    return {'size': len(body), 'sha256': sha256(body).hexdigest(), 'unneeded': 'value'}


class MarketAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.raw = {
            'sitemap.xml': sitemap(['sitemap-pages.xml', 'sitemap-ko.xml'], index=True),
            'sitemap-pages.xml': sitemap(['es/', 'fr/', 'zh-Hant/']),
            'sitemap-ko.xml': sitemap(['ko/']),
        }
        report_id = 'b' * 24 + '.html'
        for loc in MARKETS:
            detail = ('ko/' if loc == 'ko' else '') + 'reports/' + report_id
            detail_url = ORIGIN + '/' + detail
            href = 'reports/' + report_id if loc == 'ko' else '../' + detail
            url = ORIGIN + '/' + loc + '/'
            self.raw[loc + '/index.html'] = (
                f'<html lang="{loc}"><head><title>Catalog</title><meta name="description" content="Report catalog">'
                '<meta name="robots" content="index,follow">'
                f'<link rel="canonical" href="{url}"><link rel="alternate" hreflang="{loc}" href="{url}"></head>'
                f'<body><a href="{href}"><span>Published</span> research report</a></body></html>'
            ).encode()
            self.raw[detail] = (
                f'<html><head><title>Published report</title><meta name="description" content="Report summary">'
                f'<link rel="canonical" href="{detail_url}"></head>'
                '<body><h1>Report title</h1></body></html>'
            ).encode()
        self.calls = []
        self.headers = {}

    def pins(self):
        return market_discovery_pins({k: descriptor(v) for k, v in self.raw.items()}, self.raw.__getitem__, ORIGIN)

    def get(self, url):
        path = url.removeprefix(ORIGIN + '/')
        if path.endswith('/'):
            path += 'index.html'
        self.calls.append(path)
        return SimpleNamespace(status_code=200, content=self.raw[path], headers=self.headers.get(path, {}))

    def test_pins_only_public_paths_and_verifies_relative_links(self):
        pins = self.pins()
        self.assertEqual(len(pins), 9)
        self.assertTrue(all(set(pin) == {'size', 'sha256'} for pin in pins.values()))
        result = verify_market_discovery(ORIGIN, pins, self.get)
        self.assertEqual(set(result['market_report_samples']), set(MARKETS))
        self.assertTrue(result['market_report_samples']['ko'].startswith('ko/reports/'))
        self.assertEqual(len(self.calls), len(pins))
        self.assertEqual(market_discovery_pins({}, self.raw.__getitem__, ORIGIN), {})

    def test_rejects_unpinned_or_changed_paid_home_and_sitemap(self):
        pins = self.pins()
        self.raw['fr/index.html'] += b' '
        with self.assertRaisesRegex(ValueError, 'pinned release: fr/index.html'):
            verify_market_discovery(ORIGIN, pins, self.get)
        self.raw['sitemap-pages.xml'] = sitemap(['fr/', 'zh-Hant/'])
        with self.assertRaisesRegex(ValueError, 'missing or duplicated in its sitemap'):
            verify_market_discovery(ORIGIN, self.pins(), self.get)

    def test_requires_matching_canonical_language_hreflang_and_a_public_text_link(self):
        home = 'es/index.html'
        source = self.raw[home]
        for original, replacement, error in [
            (b'lang="es"', b'lang="es-ES"', 'language or hreflang'),
            (b'hreflang="es"', b'hreflang="es-MX"', 'language or hreflang'),
            (b'rel="canonical"', b'rel="alternate"', 'canonical differs'),
            (b'content="Report catalog"', b'content="  "', 'meta description'),
            (b'<a href=', b'<a rel="nofollow" href=', 'No public report title'),
            (b'<span>Published</span> research report', b'<img alt="Report">', 'No public report title'),
            (b'href="../reports/', b'href="https://other.example/reports/', 'No public report title'),
            (b'<a href=', b'<template><a href=', 'No public report title'),
            (b'index,follow', b'noindex,follow', 'blocks indexing'),
            (b'</head>', b'<meta name="bingbot" content="none"></head>', 'blocks indexing'),
        ]:
            with self.subTest(replacement=replacement):
                self.raw[home] = source.replace(original, replacement)
                with self.assertRaisesRegex(ValueError, error):
                    verify_market_discovery(ORIGIN, self.pins(), self.get)

    def test_detail_must_exist_in_manifest_be_indexable_and_keep_canonical_and_heading(self):
        path = next(p for p in self.raw if p.startswith('ko/reports/'))
        raw = self.raw.pop(path)
        with self.assertRaisesRegex(ValueError, 'outside the published manifest'):
            self.pins()
        for original, replacement, error in [
            (b'rel="canonical"', b'rel="other"', 'canonical differs'),
            (b'name="description"', b'name="keywords"', 'meta description'),
            (b'<h1>Report title</h1>', b'<h1> </h1>', 'report heading'),
        ]:
            self.raw[path] = raw.replace(original, replacement)
            with self.assertRaisesRegex(ValueError, error):
                verify_market_discovery(ORIGIN, self.pins(), self.get)
        self.raw[path] = raw
        self.headers[path] = {'x-robots-tag': 'otherbot: noindex, googlebot: nofollow'}
        with self.assertRaisesRegex(ValueError, 'blocks indexing'):
            verify_market_discovery(ORIGIN, self.pins(), self.get)
        self.headers[path] = {'x-robots-tag': 'otherbot: noindex'}
        verify_market_discovery(ORIGIN, self.pins(), self.get)


if __name__ == '__main__':
    unittest.main()
