import unittest
from verify_portal_member_index import verify


class IndexTests(unittest.TestCase):
    origin = 'https://fixture.invalid'
    public = {'items': [{'id': 'public', 'bank_code': 'OTHER'}]}
    previous = {'items': [{'id': 'retired', 'bank_code': 'JEF'}]}

    def run_check(self, paths=(), statuses=None, public=None):
        def response(url):
            path = url.removeprefix(self.origin)
            expected = 404 if 'retired.html' in path else 410
            return (statuses or {}).get(path, expected), {'X-Robots-Tag': 'noindex'}
        xml = ('<urlset>' + ''.join('<url><loc>'+self.origin+path+'</loc></url>' for path in paths)
               + '</urlset>').encode()
        return verify(self.origin, public or self.public, self.previous, xml, response)

    def test_checks_issuer_hub_private_data_member_api_and_old_report_links(self):
        self.assertEqual(self.run_check(['/reports/public.html']), {
            'previously_public_reports_removed': 1, 'anonymous_route_checks': 6,
        })
        for statuses in [{'/api/member/reports': 200}, {'/api/member/reports': 401}, {'/api/member/reports': 403}, {'/reports/retired.html': 200}, {'/ja/reports/retired.html': 200}]:
            with self.subTest(statuses=statuses), self.assertRaises(ValueError):
                self.run_check(statuses=statuses)

    def test_rejects_discovery_even_if_the_detail_page_denies_access(self):
        for path in ['/reports/retired.html', '/reports/institutions/jefferies/']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                self.run_check([path])
        with self.assertRaises(ValueError):
            self.run_check(public=self.previous)


if __name__ == '__main__':
    unittest.main()
