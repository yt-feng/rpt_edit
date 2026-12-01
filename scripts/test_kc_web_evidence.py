"""Exercise DeepSeek's documented Search and Fetch contracts without network access."""
from datetime import date
import unittest
from unittest.mock import Mock, patch

import kc_web_evidence as evidence

DAY = date(2026, 12, 1)
QUERY = "semiconductor patent filings"
URL = "https://www.wipo.int/en/publications/chip-patents"
TEXT = ("Semiconductor patent filings increased in the registration sample across three reporting offices. "
        "The counts use the first application year and consolidate patent families with multiple filings.")
PAGE = {"title": "Semiconductor patent filings", "content": "# Working paper\n\nPublished on November 27, 2026\n\n" + TEXT}


def result(url=URL, **overrides):
    return {
        "url": url, "title": "Semiconductor patent filings", "rerank_score": 2.4, "date": "2026-11-27T00:00:00Z",
        "snippet": "Search-result snippet only", "summary": "Generated summary only", "site_name": "Untrusted label",
        **overrides,
    }


def response(payload, status=200):
    return Mock(status_code=status, **{"json.return_value": payload})


class WebEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()

    def find(self, query=QUERY, **overrides):
        options = {"api_key": "test-credential", "base_url": evidence.API, "as_of": DAY, "session": self.client}
        return evidence.find_evidence(query, **{**options, **overrides})

    def test_uses_fetched_passages_actual_publisher_and_verified_date(self):
        self.client.post.side_effect = [response({"results": [result(URL + "?utm_source=search#abstract")]}), response(PAGE)]
        self.assertEqual(self.find(base_url=evidence.API + "/v1/"), [
            {"title": PAGE["title"], "publisher": "世界知识产权组织", "url": URL, "date": "2026-11-27", "passage": TEXT}])
        search, fetch = self.client.post.call_args_list
        self.assertEqual(search.args, (evidence.API + "/v1/tools/search",))
        self.assertEqual(QUERY, search.kwargs["json"]["query"])
        self.assertFalse(search.kwargs["json"]["need_content"])
        self.assertEqual(fetch.args, (evidence.API + "/v1/tools/fetch",))
        self.assertEqual(fetch.kwargs["json"], {"url": URL})
        for call in (search, fetch):
            self.assertFalse(call.kwargs["allow_redirects"])
            self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer test-credential")

    def test_skips_unknown_hosts_authority_spoofs_future_dates_and_low_relevance(self):
        blocked = ["https://www.brookings.edu/articles/file", "https://www.wipo.int.attacker.example/paper",
                   "https://unverified.wipo.int/article", "https://user@www.wipo.int/article", "http://www.wipo.int/report",
                   "https://wipo.int/redirect?url=https://example.org", "https://wipo.int/file?token=hidden",
                   "https://wipo.int/search?q=patents", "https://wipo.int:9910/paper"]
        for url in blocked:
            self.assertEqual(evidence.source_url(url), "", url)
        candidates = [result(u) for u in blocked] + [result(date="2026-12-02T00:00:00Z"), result(date="bogus"),
                                                      result(rerank_score=0.2), result(rerank_score="2.5")]
        self.client.post.return_value = response({"results": candidates})
        self.assertEqual(self.find(), [])
        self.assertEqual(self.client.post.call_count, 2)

    def test_stops_after_two_verified_pages_from_independent_publishers(self):
        other = "https://www.oecd.org/en/publications/chip-research.html"
        self.client.post.side_effect = [response({"results": [result(), result(URL + "#abstract"),
                                                              result(URL + "-other"), result(other)]}),
                                        response(PAGE), response(PAGE)]
        self.assertEqual([row["url"] for row in self.find()], [URL, other])
        self.assertEqual(self.client.post.call_count, 3)

    def test_unavailable_or_irrelevant_pages_never_fall_back_to_snippets(self):
        bad_pages = [
            {**PAGE, "content": "Cloud service technical support."},
            {**PAGE, "content": "We fielded a survey on aggregate coffee consumption across three territories and recorded reported tastes."},
            {**PAGE, "title": "Access denied", "content": TEXT},
            {**PAGE, "content": "# Latest findings\n\n2 December 2026\n\n" + TEXT},
            {**PAGE, "content": "# Latest findings\n\n2026年12月2日\n\n" + TEXT},
        ]
        for payload in bad_pages:
            with self.subTest(payload=payload):
                self.client.post.side_effect = [response({"results": [result()]}), response(payload), response({"results": []})]
                self.assertEqual(self.find(), [])
        self.client.post.side_effect = [response({"results": [result()]}), response({**PAGE, "content": TEXT})]
        self.assertEqual(self.find()[0]["date"], "")

    def test_untrusted_endpoint_or_nonpublic_query_skips_all_network(self):
        for target in ["https://api.deepseek.com.invalid", "http://api.deepseek.com",
                       "https://api.deepseek.com:9999", "https://api.deepseek.com/redirect"]:
            self.assertEqual(self.find(base_url=target), [])
        for query in ["", " ", "mail me@example.org", "https://example.org", "line\nbody", "x" * 129]:
            self.assertEqual(self.find(query), [])
        self.assertEqual(self.find(api_key=""), [])
        self.client.post.assert_not_called()

    def test_retries_only_transient_status_and_rejects_redirect_auth_or_empty_results(self):
        with patch.object(evidence.time, "sleep") as sleep:
            self.client.post.side_effect = [response({}, 429), response({"results": [result()]}), response(PAGE)]
            self.assertEqual(len(self.find()), 1)
            sleep.assert_called_once()
        for status in (302, 401, 402, 403):
            with self.subTest(status=status), self.assertLogs(evidence.LOG, "WARNING"):
                self.client.post.side_effect = [response({}, status)]
                self.assertEqual(self.find(), [])
        for payload in ({}, {"results": "invalid"}):
            self.client.post.side_effect = [response(payload)]
            self.assertEqual(self.find(), [])

    def test_excludes_original_across_title_wrappers_and_urls_but_keeps_independent_same_publisher(self):
        original = "WIPO_World-Intellectual-Property-Indicators-2026_abcdef01.pdf"
        wrapped = result(URL, title="World Intellectual Property Indicators 2026 | WIPO")
        slugged = result(URL + "/world-intellectual-property-indicators-2026/en/index.html")
        original_url = "https://www.wipo.int/publications/en/details.jsp?id=4886"
        same_url = result(original_url + "&utm_medium=email")
        other_edition = result(URL + "-prior", title="World Intellectual Property Indicators 2025")
        self.client.post.side_effect = [
            response({"results": [wrapped, slugged, same_url, other_edition]}),
            response({**PAGE, "title": other_edition["title"]}),
        ]
        found = self.find(exclude_source_title=original, exclude_source_url=original_url)
        self.assertEqual([r["url"] for r in found], [other_edition["url"]])
        self.assertEqual(self.client.post.call_count, 2)
        self.assertFalse(evidence._same_report("Use of artificial intelligence in enterprises",
                                               "Use of artificial intelligence in universities"))
        self.assertNotIn(original, str(self.client.post.call_args_list))

    def test_drops_original_hidden_in_fetched_title_or_heading_and_wrong_page_after_redirect(self):
        original = "Enterprise AI adoption barriers"
        indexed = result(title="Enterprise AI adoption and patent filings")
        for page in ({**PAGE, "title": original + " | WIPO"},
                     {**PAGE, "content": "# " + original + "\\n\\n" + TEXT},
                     {**PAGE, "title": "Enterprise navigation directory"}):
            with self.subTest(title=page["title"]):
                self.client.post.side_effect = [response({"results": [indexed]}), response(page), response({"results": []})]
                self.assertEqual(self.find(exclude_source_title=original), [])
        for url in ("https://wipo.int/redirect.aspx", "https://wipo.int/outbound/news",
                    "https://wipo.int/portal?destination=https://example.org", "https://wipo.int/article?k=%2F%2Fforeign",
                    "https://wipo.int/article%5Cfoo", "https://wipo.int/%2f%2fevil", "https://wipo.int/go?returnUrl=x"):
            self.assertEqual(evidence.source_url(url), "", url)

    def test_removes_auxiliary_tracking_and_keeps_public_document_identifiers(self):
        tracking = "hubs_content-cta=footer-features-analytics&hubs_content=www.hubspot.es%2Fbusiness-templates&list_view=true"
        self.assertEqual(evidence.source_url(URL + "?" + tracking), URL)
        self.assertEqual(evidence.source_url(URL + "?id=4886&" + tracking + "&title=Annual_Report"),
                         URL + "?id=4886&title=Annual_Report")
        self.assertEqual(evidence.source_url(URL + "?id=4886&" + tracking + "&next=private"), "")

    def test_empty_open_results_use_scoped_fallback_keeping_full_original_topic(self):
        topic = "enterprise AI adoption and digital skills"
        result_url = "https://ec.europa.eu/eurostat/statistics-explained/index.php?title=Digital_skills"
        text = "The enterprise AI adoption survey cross-tabulates enterprise size with digital skills training by country."
        self.client.post.side_effect = [response({"results": []}),
                                        response({"results": [result(result_url, title="Enterprise AI adoption")]}),
                                        response({"title": "Enterprise AI adoption | Eurostat", "content": text})]
        rows = self.find(topic, exclude_source_title="Use of artificial intelligence in enterprises")
        self.assertEqual([row["publisher"] for row in rows], ["欧盟统计局"])
        self.assertEqual(self.client.post.call_args_list[0].kwargs["json"]["query"], topic)
        sent = self.client.post.call_args_list[1].kwargs["json"]["query"]
        self.assertTrue(sent.startswith(topic))
        self.assertIn("site:ec.europa.eu", sent)
        self.assertLessEqual(len(sent), 128)
        longest = "semiconductor " + "x" * 114
        self.assertEqual(evidence._scoped_query(longest), longest)

    def test_two_dead_open_pages_then_scoped_recovery_skips_duplicates(self):
        other = "https://www.nist.gov/publications/chip-research"
        third = "https://www.oecd.org/en/publications/chip-sector"
        fourth = "https://www.epo.org/en/reports/chip-technology"
        self.client.post.side_effect = [
            response({"results": [result(), result(other)]}), response({}, 404), response({}, 404),
            response({"results": [result(URL + "#top"), result(other), result(third), result(fourth)]}),
            response(PAGE), response(PAGE),
        ]
        with self.assertLogs(evidence.LOG, "WARNING"):
            rows = self.find()
        self.assertEqual([row["url"] for row in rows], [third, fourth])
        calls = [call.kwargs["json"] for call in self.client.post.call_args_list]
        self.assertEqual(calls[0]["query"], QUERY)
        self.assertIn("site:wipo.int", calls[3]["query"])
        self.assertEqual([body["url"] for body in calls if "url" in body], [URL, other, third, fourth])

    def test_continues_open_search_after_misses_without_scoping_verified_pages(self):
        urls = [URL + str(i) for i in range(5)]
        self.client.post.side_effect = [
            response({"results": [result(url) for url in urls]}),
            response({}, 404), response(PAGE), response({}, 404), response(PAGE),
        ]
        with self.assertLogs(evidence.LOG, "WARNING"):
            rows = self.find()
        self.assertEqual([row["url"] for row in rows], [urls[1], urls[3]])
        calls = [call.kwargs["json"] for call in self.client.post.call_args_list]
        self.assertEqual([body["query"] for body in calls if "query" in body], [QUERY])
        self.assertEqual([body["url"] for body in calls if "url" in body], urls[:4])

    def test_empty_fallback_keeps_open_candidates_and_never_exceeds_four_distinct_urls(self):
        urls = [URL + str(i) for i in range(5)]
        self.client.post.side_effect = [
            response({"results": [result(url) for url in urls]}),
            response({}, 404), response({}, 404), response({"results": [result(urls[0])]}),
            response({}, 404), response({}, 404),
        ]
        with self.assertLogs(evidence.LOG, "WARNING"):
            self.assertEqual(self.find(), [])
        calls = [call.kwargs["json"] for call in self.client.post.call_args_list]
        self.assertEqual([body["url"] for body in calls if "url" in body], urls[:4])

    def test_no_specialist_sites_does_not_repeat_identical_search(self):
        self.client.post.side_effect = [response({"results": []})]
        self.assertEqual(self.find("consumer prices"), [])
        self.assertEqual(self.client.post.call_count, 1)

    def test_chinese_query_can_retrieve_chinese_publisher_prose(self):
        words = "半导体专利申请"
        body = "根据各地区提交的年度记录，半导体专利申请数量持续增加，比较采用统一的申请日期和同族专利口径。" * 2
        self.client.post.side_effect = [response({"results": [result(title=words)]}), response({"title": words, "content": body})]
        self.assertEqual(self.find(words)[0]["passage"], body)


if __name__ == "__main__":
    unittest.main()
