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
        self.assertIn(QUERY, search.kwargs["json"]["query"])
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
        self.assertEqual(self.client.post.call_count, 1)

    def test_max_two_distinct_urls_prefers_independent_sources_and_preserves_query(self):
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
                self.client.post.side_effect = [response({"results": [result()]}), response(payload)]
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
        for payload in ({}, {"results": []}, {"results": "invalid"}):
            self.client.post.side_effect = [response(payload)]
            self.assertEqual(self.find(), [])

    def test_chinese_query_can_retrieve_chinese_publisher_prose(self):
        words = "半导体专利申请"
        body = "根据各地区提交的年度记录，半导体专利申请数量持续增加，比较采用统一的申请日期和同族专利口径。" * 2
        self.client.post.side_effect = [response({"results": [result(title=words)]}), response({"title": words, "content": body})]
        self.assertEqual(self.find(words)[0]["passage"], body)


if __name__ == "__main__":
    unittest.main()
