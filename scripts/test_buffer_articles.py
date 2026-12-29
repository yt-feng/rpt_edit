"""Offline checks for article selection, Chinese copy and release verification."""
from datetime import date, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import buffer_articles as articles
from build_portal_suite_site import blog_article_fingerprint, render_blog_article
from fetch_release_asset import FetchError


DAY = date(2026, 12, 12)
TITLE = "研究院：加拿大企业投资回升，哪些行业开始添置新设备"
LEAD = "加拿大企业第三季度新增设备投资同比增长14%，其中运输设备的采购增幅最大。"
SECOND = "调查覆盖了当地六百家企业，受访者将资金成本和订单恢复列为更新设备的主要原因。"
TAIL = "研究还对比了不同规模企业的采购意向，发现中小企业更偏好从本地供应商处采购。"


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        archive = patch.object(articles, "ARCHIVE", self.root)
        archive.start()
        self.addCleanup(archive.stop)

    def archive(self, day=DAY, title=TITLE, lead=LEAD, source="consulting", report="Canada-2026"):
        lines = [
            "外资精译", title, "导语：" + lead, lead, SECOND, TAIL,
            "该研究还观察到企业在不同季度的投资时间有所差异。" * 4,
            "欢迎扫码加入知识星球，阅读更多投行研报原文。", "本期研报 " + report,
            "更新信息参见portal.example.invalid",
        ]
        content = "".join(f"<p>{s}</p>" for s in lines)
        short_title = title.split("，")[0]
        fingerprint = blog_article_fingerprint(short_title, content)
        record = {
            "schema_version": 1, "title": short_title, "content": content, "source": source,
            "slug": f"{day:%Y%m%d}-{fingerprint[:16]}", "fingerprint": fingerprint,
            "digest": "列表摘要有截断，数据分别为", "date": day.isoformat(),
            "origins": [{"source": source, "date": day.isoformat()}],
        }
        target = self.root / day.strftime("%Y%m%d") / (fingerprint + ".json")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(record), encoding="utf-8")
        return record, target

    def test_publication_credit_stays_literal_and_isolated_from_source_text(self):
        self.assertRegex(articles.BRAND, r"^[a-z0-9]+$")
        self.assertTrue(articles.ORIGIN.startswith("https://" + articles.BRAND + "."))
        item = articles.Article("ref", "id", "高盛：报告覆盖企业设备采购的变化", [LEAD, SECOND])
        for service in ("twitter", "linkedin", "youtube"):
            old = item.text(service, label="Former")
            self.assertEqual(item.text(service), old.replace("Former", articles.BRAND))
        self.assertTrue(item.video_title.endswith(" · " + articles.BRAND))

    def test_complete_headline_clean_copy_and_weighted_limit(self):
        self.archive(lead=LEAD + "调查" * 90 + "。")
        item, = articles.candidates(DAY)
        self.assertEqual(item.title, TITLE)
        self.assertEqual(item.twitter_lead(), LEAD)
        self.assertEqual(item.paragraphs.count(LEAD + "调查" * 90 + "。"), 1)
        for channel in ("twitter", "linkedin", "youtube"):
            value = item.text(channel)
            if channel == "youtube":
                self.assertTrue(value.startswith(LEAD))
                self.assertTrue(value.endswith(item.url))
            else:
                self.assertTrue(value.startswith(TITLE))
                self.assertTrue(value.endswith(item.url + f"?utm_source={channel}&utm_medium=social&utm_campaign=buffer"))
            self.assertEqual(value.partition(item.url)[0].count(articles.BRAND), 1)
            self.assertEqual(value.count(item.url), 1)
            self.assertNotRegex(value, r"导语|扫码|本期研报|外资精译|列表摘要|更新信息|…")
        self.assertLessEqual(articles._weight(item.text("twitter").partition(item.url)[0]) + 23, 280)
        self.assertEqual(articles._weight("甲乙AI1.5%"), 10)
        self.assertIn(SECOND, item.text("linkedin"))
        self.assertGreater(len(item.text("linkedin")), len(item.text("youtube")))
        with self.assertRaises(ValueError):
            item.text("other")

    def test_issuer_is_a_byline_not_the_company_being_studied(self):
        for source, expected in (("高盛", "高盛"), ("Bernstein Research", "伯恩斯坦"),
                                 ("J.P. Morgan", "摩根大通"), ("美银证券", "美银"),
                                 ("世界银行", "世界银行"), ("波士顿咨询", "波士顿咨询")):
            topic = "花旗在加拿大的设备投资预计增长14%"
            item = articles.Article("ref", "id", f"{source}：{topic}", [LEAD, SECOND])
            self.assertEqual(item.video_title, f"{topic}｜{expected}研报解读 · {articles.BRAND}")
            self.assertLessEqual(len(item.video_title), 100)
            for channel in ("twitter", "linkedin", "youtube"):
                text = item.text(channel)
                self.assertEqual(text.count(expected + "研报解读"), 1)
                self.assertNotIn("花旗研报解读", text)
                self.assertIn(LEAD, text)
                self.assertEqual(text.partition(item.url)[0].count(articles.BRAND), 1)
        for title in ("高盛集团股价：加拿大投资回升", "专题：高盛和伯恩斯坦的不同看法",
                      "Goldman Sachs Group Inc：季度业绩", "利率展望与企业投资"):
            self.assertEqual(articles.social_headline(title), title)

    def test_contradictory_report_is_not_promoted(self):
        self.archive(title="高盛：加拿大企业正在增加设备投资", report="18-Bernstein-Canada")
        item, = articles.candidates(DAY)
        self.assertTrue(item.issuer_conflict)
        with self.assertRaises(ValueError):
            item.text("linkedin")

    def test_compact_x_preserves_complete_evidence_credit_and_link(self):
        lead = "加拿大企业去年采购设备的预算有所增加，" * 5 + "同比增长14%。"
        item = articles.Article("ref", "id", "伯恩斯坦：加拿大运输企业为何在今年增加设备采购预算", [lead, SECOND])
        text = item.text("twitter")
        self.assertTrue(text.startswith(lead))
        self.assertIn(f"{articles.BRAND} · 伯恩斯坦研报解读", text)
        self.assertLessEqual(articles._weight(text.partition(item.url)[0]) + 23, 280)

    def test_x_counts_tickers_as_links_before_picking_complete_sentences(self):
        # The queued copy weighed 286 in twitter-text, despite a local count of 272.
        title = "高盛：兆易创新四季度收入环比回落，2027年净利预测却上调41%"
        lead = "高盛在12月18日发布的兆易创新（603986.SS）报告中，把2027年净利润预测从100.42亿元上调到141.10亿元，幅度41%。"
        extra = "同一份报告里，公司2026年四季度收入预计环比下降，原因是季节性偏弱。"
        item = articles.Article("ref", "id", title, [lead + extra, SECOND])
        copy = item.twitter_copy()
        self.assertEqual(copy, f"{articles.social_headline(title)}\n\n{lead}\n\n{articles.BRAND} ")
        self.assertEqual(articles._twitter_copy_weight(copy) + 23, 213 + len(articles.BRAND))
        self.assertIn(extra, item.text("linkedin"))
        self.assertEqual(articles._twitter_copy_weight("TWST.US、2343.HK、3.14%"), 23 * 2 + 4 + 5)

    def test_x_counts_domains_in_headlines_and_compact_copy_too(self):
        lead = "根据最新调查，" + "企业本年度的设备采购支出同比增长" * 6 + "14%。"
        item = articles.Article("ref", "id", "高盛：TWST.US", [lead, SECOND])
        self.assertEqual(item.twitter_copy(), f"{lead}\n\n{articles.BRAND} · 高盛研报解读 ")
        oversized = articles.Article("ref", "id", TITLE, [lead[:-1] + "（TWST.US、VLO.US）。", SECOND])
        self.assertEqual(oversized.twitter_copy(), "")
        with self.assertRaisesRegex(ValueError, "No full sentence"):
            oversized.text("twitter")

    def test_dedup_preserves_newest_report_and_rotates_publishers(self):
        self.archive()
        self.archive(day=DAY - timedelta(days=1), title="研究院：设备采购增长了多少",
                     lead="同一份报告重新整理成一篇不同的文章，标题也发生了变化。")
        self.archive(day=DAY - timedelta(days=1), title="另一家机构：跨境货运订单量增加",
                     lead="新增货运订单主要集中在跨境电商，港口货物流转速度加快。", report="Freight")
        self.archive(title="另一家机构：居民消费为何出现分化",
                     lead="消费统计显示各地居民支出出现分化，餐饮和出行支出持续回暖。", report="Consumer")
        self.archive(title="研究院：汽车零部件销售增速放缓",
                     lead="汽车零部件市场的增长有所放缓，主要因为去年基数较高。", report="Auto")
        recent = articles.candidates(DAY, days=1)
        self.assertEqual(len(recent), 3)
        self.assertNotEqual(*[a.title.partition("：")[0] for a in recent[:2]])
        full = articles.candidates(DAY)
        self.assertEqual(full[:3], recent)
        self.assertTrue(any(len(item.related_slugs) == 2 and len(item.related_titles) == 2 for item in full))
        self.assertEqual(len(full), 4)
        self.assertIn("跨境货运", full[-1].title)
        self.assertEqual(len({x.report_key for x in full}), 4)

    def test_report_key_survives_renumbering_and_footer_language_change(self):
        source = {"source": "xhs_notes", "source_report_name": "0001-41-Nomura-Macro view-261210.pdf"}
        first = articles._report_key(source, [])
        self.assertEqual(first, articles._report_key(source, ["Original report: 22-Nomura-Macro view-261210"]))
        self.assertEqual(first, articles._report_key(source, ["本期研报　18-Nomura-Macro view-261210"]))
        self.assertNotEqual(first, articles._report_key(source, ["本期研报 18-Nomura-Macro view-261211"]))
        self.assertEqual(len(first), 64)

    def test_excludes_unsupported_foreign_withheld_or_damaged_records(self):
        self.archive(source="legacy")
        self.archive(title="A report on global manufacturing and a new cycle of investments")
        self.archive(title="研究院：企业在不同地区采购设备的原因分别为")
        self.archive(title="研究院：投资为什么会回升…")
        self.archive(lead="杰富瑞发布了一份设备采购报告，预计未来两年投资将继续复苏。")
        self.archive(lead="企业采购计划" * 35 + "。")
        raw, target = self.archive()
        raw["content"] = raw["content"].replace("14%", "99%")
        target.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(articles.candidates(DAY), [])

    def test_requires_readable_exact_live_page(self):
        raw, _ = self.archive()
        item, = articles.candidates(DAY)
        page = render_blog_article(raw, articles.ORIGIN)

        def fetch(url, path, **kwargs):
            self.assertEqual(url, item.url)
            self.assertLessEqual(kwargs["max_total_time"], 8)
            self.assertEqual(kwargs["attempts"], 1)
            path.write_text(document, encoding="utf-8")

        with patch.object(articles, "fetch_release_asset", side_effect=fetch):
            document = page
            self.assertTrue(articles.is_public(item))
            for document in (page.replace(item.url, articles.ORIGIN), "<html>ok</html>",
                             page.replace("14%", "98%")):
                self.assertFalse(articles.is_public(item))
        with patch.object(articles, "fetch_release_asset", side_effect=FetchError("timeout")):
            self.assertFalse(articles.is_public(item))

    def test_boundary_avoids_cutting_paired_quotes_and_incomplete_tail(self):
        sentence = "报告给出了两项测算。"
        quoted = "负责人解释说，“这项测算只覆盖当地企业。不含外地企业。”"
        self.assertEqual(articles._excerpt(sentence + quoted, len(sentence + quoted) - 1), sentence)
        self.assertEqual(articles._excerpt(sentence + "还有一部分", 100), sentence)


if __name__ == "__main__":
    unittest.main()
