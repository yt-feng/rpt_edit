"""Offline tests for the public report / Chinese interpretation links."""
from __future__ import annotations

import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import portal_public_readings as readings
from portal_reading_pairs import add_comparisons
from portal_recent_guides import PublicSite


ORIGIN = "https://portal.example.invalid"
RID = "1" * 24
REPORT = ORIGIN + "/reports/" + RID + ".html"
PATH = "/blog/20260825-1234567890abcdef.html"
BLOG = ORIGIN + PATH
HEADLINE = "存储器周期的三个观察点 | KC桌面"
SUMMARY = "报告比较了产能、交货期与下游库存的变化。"


def page(node, url, attrs, links):
    schema = json.dumps({"@context": "https://schema.org", "@graph": [node]}, ensure_ascii=False)
    return (f'<html><head><link rel="canonical" href="{url}">'
            '<meta name="robots" content="index,follow,max-snippet:-1">'
            f'<script type="application/ld+json">{schema}</script></head>'
            f'<body {attrs}>{links}<div>Unrelated content</div></body></html>').encode()


def report(**changes):
    data = {"@type": "Report", "@id": REPORT + "#report", "identifier": RID, "url": REPORT,
            "subjectOf": [{"@type": "BlogPosting", "url": BLOG, "headline": HEADLINE}]}
    data.update(changes)
    return page(data, REPORT, f'data-page="seo-report" data-source="catalog" data-report-id="{RID}"',
                f'<section class="report-interpretations"><a href="{BLOG}">{HEADLINE}</a></section>')


def article(**changes):
    data = {"@type": "BlogPosting", "headline": HEADLINE, "url": BLOG,
            "description": SUMMARY + " 本文由KC桌面整理发布。",
            "inLanguage": "zh-Hans", "datePublished": "2026-08-25",
            "citation": {"@type": "Report", "@id": REPORT + "#report", "url": REPORT},
            "isBasedOn": {"@id": REPORT + "#report"}}
    data.update(changes)
    return page(data, BLOG, 'data-page="blog-article" data-source="blog"',
                f'<aside class="blog-source-card"><a href="{REPORT}">Original</a></aside>')


def response(**changes):
    fields = {"content": article(), "url": BLOG, "status_code": 200,
              "headers": {"Content-Type": "text/html; charset=UTF-8"}}
    return SimpleNamespace(**{**fields, **changes})


class PublicReadingsTest(unittest.TestCase):
    def test_only_canonical_articles_can_have_verified_citations(self):
        def check(path=PATH, catalog=None, **changes):
            return readings.public_article(path, ORIGIN, catalog or {}, lambda _: response(**changes))
        self.assertEqual(check(catalog={RID:True})["cites"], RID)
        self.assertNotIn("cites", check())
        self.assertNotIn("cites", check(catalog={RID:True},content=article(isBasedOn={})))
        self.assertIsNone(check(path=PATH+"?token=x"))
        self.assertIsNone(check(status_code=301))
        self.assertIsNone(check(content=article().replace(b"index,follow",b"noindex,follow")))

    def test_mapped_cards_only_and_no_source_fields_copied(self):
        site = object.__new__(PublicSite)
        site.origin = ORIGIN
        site.originals = {}
        site.reading_pages = {RID: report()}
        rows = [dict(id=RID, path="/reports/" + RID + ".html"),
                dict(id="hot:"+"2"*16, report_id=RID, path="/reports/" + RID + ".html"),
                dict(id="hot:"+"3"*16, report_id="", path="/doc.html"),
                dict(id=RID, path="/unrelated")]
        with patch.object(PublicSite, "__init__", return_value=None), patch.object(PublicSite, "get", return_value=response()) as fetch:
            site.add_readings(rows)
        self.assertEqual(fetch.call_count, 2)
        for row in rows[:2]:
            self.assertEqual(row["reading"]["path"], PATH)
        for row in rows[2:]:
            self.assertNotIn("reading",row)

    def test_public_english_title_must_be_present_on_the_report_itself(self):
        site = object.__new__(PublicSite)
        site.origin = ORIGIN
        site.pages, site.originals, site.reading_pages = {}, {}, {}
        alt = "China 2027 Outlook and Growth"
        title = "中国经济展望与增长路径"
        body = report().replace(b'"subjectOf"',b'"ignored"').replace(b"</body>",
            f"<h2>英文标题</h2><p>{alt}</p><p>unrelated</p></body>".encode())
        site.get = Mock(return_value=response(content=body))
        self.assertTrue(site.live(RID))
        rows = [dict(id=RID, title=title, path="/reports/"+RID+".html")]
        site.add_readings(rows)
        self.assertEqual(rows[0]["title"],title+" · "+alt)
        site.add_readings(rows)
        self.assertEqual(rows[0]["title"].count(alt),1)

    def test_questions_require_both_titles_and_are_unique(self):
        def pair(related):
            return dict(title="人民币固定汇率模型", related=[dict(title=v) for v in related])
        rows = [pair([]), pair(["美元中间价模型"]), pair(["人民币市场跟踪"]),
                pair(["CNY fixing model"]), pair(["人民币定盘模型"])]
        add_comparisons(rows)
        self.assertEqual([i for i,r in enumerate(rows) if "comparison" in r], [3])
        self.assertIn("预测误差",rows[3]["comparison"]["question"])
        self.assertIn("绝对值",rows[3]["comparison"]["note"])

    def test_only_the_public_metadata_is_returned_and_one_candidate_is_fetched(self):
        get = Mock(return_value=response())
        content = report(subjectOf=[{"@type": "BlogPosting", "url": BLOG, "headline": HEADLINE}] * 6)
        self.assertEqual(readings.readings_from_page(content, ORIGIN, RID, get),
                         {"path": PATH, "title": "存储器周期的三个观察点", "description": SUMMARY})
        get.assert_called_once_with(PATH)

    def test_unrelated_or_non_public_reports_never_request_an_article(self):
        get = Mock()
        for content in (
            b"not a public report", report(identifier="2" * 24), report(subjectOf=[]),
            report().replace(b"report-interpretations", b"related-reports"),
            report().replace(b"seo-report", b"blog-article"),
            report().replace(b"index,follow", b"noindex,follow"),
            report().replace(b'data-report-id="1', b'data-report-id="2'),
            report().replace(b'rel="canonical"', b'rel="alternate"'),
            report().replace(b'"subjectOf":', b'"subjectOf": invalid'),
            report() + b"x" * (512 * 1024), report() + b"\xff",
        ):
            self.assertIsNone(readings.readings_from_page(content, ORIGIN, RID, get))
        get.assert_not_called()

    def test_only_an_exact_same_origin_article_path_can_be_fetched(self):
        get = Mock()
        for url in (PATH, "//example.invalid" + PATH, ORIGIN + ".evil" + PATH,
                    BLOG + "?key=secret", BLOG + "#section", BLOG.replace("/blog/", "/en/blog/"),
                    BLOG.replace("/blog/", "/blog/../"), BLOG.replace("20260825", "20261340"),
                    BLOG.replace("20260825", "20990101"), BLOG.replace("20260825", "bbg-20260825")):
            content = report().replace(BLOG.encode(), url.encode())
            self.assertIsNone(readings.readings_from_page(content, ORIGIN, RID, get))
        get.assert_not_called()

    def test_invalid_article_or_unverified_reverse_link_is_omitted(self):
        for payload in (
            response(status_code=302), response(status_code=410), response(history=[True]),
            response(url=ORIGIN + "/login"), response(headers={"Content-Type": "application/json"}),
            response(headers={"content-type": "text/html", "X-Robots-Tag": "noindex"}),
            response(content=article().replace(b"index,follow", b"index,nosnippet")),
            response(content=article().replace(b"blog-source-card", b"blog-related-discovery")),
            response(content=article().replace(b'rel="canonical"', b'rel="alternate"')),
            response(content=article(citation={"@type": "Report", "@id": REPORT+"#report", "url": REPORT+"2"})),
            response(content=article(isBasedOn={"@id": REPORT + "#other"})),
            response(content=article(inLanguage="en")), response(content=article(headline="Other")),
            response(content=article(datePublished="2026-08-26")), response(content=b"<html>"),
        ):
            self.assertIsNone(readings.readings_from_page(report(), ORIGIN, RID, lambda _: payload))

    def test_sensitive_and_non_editorial_descriptions_are_omitted(self):
        for text in ("", "x" * 301, "<img>", "mailto:test@example.invalid", "13800000000",
                     "token=example", "https://example.invalid/", "www.example.invalid",
                     "阅读《报告》的中文解读及来源信息。", "隐\u200b藏", "x\x00y"):
            get = Mock(return_value=response(content=article(description=text)))
            self.assertIsNone(readings.readings_from_page(report(), ORIGIN, RID, get))

    def test_errors_and_slow_reads_do_not_block_the_report(self):
        failed = Mock(side_effect=RuntimeError("network"))
        self.assertIsNone(readings.readings_from_page(report(), ORIGIN, RID, failed))
        failed.assert_called_once_with(PATH)
        release = threading.Event()
        try:
            with patch.object(readings, "WAIT_SECONDS", 0.02):
                self.assertIsNone(readings.readings_from_page(
                    report(), ORIGIN, RID, lambda _: (release.wait(1), response())[1]))
        finally:
            release.set()


if __name__ == "__main__":
    unittest.main()
