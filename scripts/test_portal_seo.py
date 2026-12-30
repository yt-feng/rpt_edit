#!/usr/bin/env python3

from __future__ import annotations

from datetime import date
from html import unescape
import json
from pathlib import Path
import re
import shutil
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_portal_suite_site as builder  # noqa: E402
import submit_portal_indexnow as indexnow  # noqa: E402


def sample_item(report_id: str, title_zh: str, report_date: str, institution: str = "GS") -> dict:
    return {
        "id": report_id,
        "title": f"English title {report_id}",
        "title_zh": title_zh,
        "date_folder": report_date,
        "bank_code": institution,
        "bank_name": "高盛" if institution == "GS" else "摩根士丹利",
        "industry": "Macro / FX / Rates",
        "page_count": 18,
        "available": True,
        "pdf_archived": False,
        "server_modified": f"{report_date}T08:00:00Z",
    }


def first_json_ld(page: str) -> dict:
    match = re.search(r'<script type="application/ld\+json">\s*(.*?)\s*</script>', page, flags=re.S)
    if not match:
        raise AssertionError("page does not contain JSON-LD")
    return json.loads(match.group(1))


def graph_node(schema: dict, schema_type: str) -> dict:
    for node in schema.get("@graph", []):
        if node.get("@type") == schema_type:
            return node
    raise AssertionError(f"JSON-LD graph does not contain {schema_type}")


def sitemap_lastmods(path: Path) -> dict[str, str]:
    root = ET.parse(path).getroot()
    return {
        str(row.findtext("./{*}loc") or ""): str(row.findtext("./{*}lastmod") or "")
        for row in root.findall("./{*}url")
    }


class SeoOutputTests(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = {
            "updated_at_bjt": "2026-07-17 09:30:00 +0800",
            "items": [
                sample_item("report-a", "全球利率与汇率展望", "2026-07-17"),
                sample_item("report-b", "亚洲宏观策略周报", "2026-07-16"),
                sample_item("report-c", "全球资产配置观察", "2026-07-15", "MS"),
            ],
        }

    def test_public_catalog_and_search_text_remove_aggregator_brand_only(self) -> None:
        item = sample_item("source-branded", "NashAI：人工智能展望", "2026-07-17")
        item.update({
            "title": "Reportify | Global AI Outlook",
            "filename": "Reportify_Global_AI_Outlook.pdf",
            "bank_code": "Nash AI",
            "bank_name": "NashAI",
        })
        public = builder.public_catalog({"items": [item]})["items"][0]
        self.assertEqual(public["title"], "Global AI Outlook")
        self.assertEqual(public["title_zh"], "人工智能展望")
        self.assertEqual(public["filename"], "Global_AI_Outlook.pdf")
        self.assertEqual(public["bank_name"], "")

        chunks: list[str] = []
        builder.append_unique_text(chunks, "From reportify.cn · HIBOR outlook")
        self.assertEqual(chunks, ["hibor outlook"])
        self.assertEqual(builder.public_source_text("Ｎａｓｈ\u200bＡＩ：Outlook"), "Outlook")

    def test_public_password_rule_label_uses_canonical_brand(self) -> None:
        rules = builder.public_password_rules({
            "schema_version": 1,
            "default_group": "default",
            "groups": [{
                "id": "default",
                "label": "Portal Suite default",
                "password_sha256": "digest",
                "active": True,
            }],
        })
        self.assertEqual(rules["groups"][0]["label"], "KC桌面 default")

    def test_generates_engine_specific_discovery_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, self.catalog)

            sitemap_index = ET.parse(output / "sitemap.xml").getroot()
            self.assertTrue(sitemap_index.tag.endswith("sitemapindex"))

            baidu = ET.parse(output / "sitemap-baidu.xml").getroot()
            self.assertTrue(baidu.tag.endswith("urlset"))
            baidu_text = (output / "sitemap-baidu.xml").read_text(encoding="utf-8")
            sogou_text = (output / "sitemap-sogou.xml").read_text(encoding="utf-8")
            self.assertIn("https://portal.example.invalid/reports/report-a.html", baidu_text)
            self.assertNotIn("report.html?", baidu_text)
            self.assertNotIn("password=", baidu_text)
            for locale in indexnow.LOCALIZED_LOCALES:
                self.assertNotIn(f"/{locale}/", baidu_text)
                self.assertNotIn(f"/{locale}/", sogou_text)

            robots = (output / "robots.txt").read_text(encoding="utf-8")
            self.assertIn("User-agent: OAI-SearchBot", robots)
            self.assertIn("User-agent: PerplexityBot", robots)
            self.assertIn("User-agent: ChatGPT-User", robots)
            self.assertIn("User-agent: Claude-SearchBot", robots)
            self.assertIn("User-agent: Claude-User", robots)
            self.assertIn("User-agent: GPTBot\nDisallow: /", robots)
            self.assertIn("User-agent: Google-Extended\nDisallow: /", robots)
            self.assertIn("Sitemap: https://portal.example.invalid/sitemap-baidu.xml", robots)
            self.assertIn("Sitemap: https://portal.example.invalid/sitemap-sogou.xml", robots)
            self.assertNotIn("newsfeed.html", baidu_text)

            key_file = output / f"{builder.INDEXNOW_KEY}.txt"
            self.assertEqual(key_file.read_text(encoding="utf-8").strip(), builder.INDEXNOW_KEY)

            feed = ET.parse(output / "feed.xml").getroot()
            self.assertEqual(len(feed.findall("./channel/item")), 3)
            self.assertTrue((output / "llms-full.txt").exists())

    def test_builds_bernstein_entity_hub_and_lightweight_detail_shards(self) -> None:
        bernstein = sample_item("be-report", "人工智能行业展望", "2026-07-18", "Bernstein")
        bernstein["bank_name"] = "伯恩斯坦"
        catalog = {
            "updated_at_bjt": "2026-07-18 09:30:00 +0800",
            "items": [bernstein, *self.catalog["items"]],
        }
        article = {
            "slug": "bernstein-ai-view",
            "title": "伯恩斯坦人工智能观点",
            "digest": "研究观点摘要",
            "content": "<p>Bernstein Research 行业观察。</p>",
            "date": "2026-07-18",
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, catalog, blog_articles=[article])

            hub = (output / "reports" / "institutions" / "bernstein" / "index.html").read_text(encoding="utf-8")
            self.assertIn("伯恩斯坦研报（Bernstein Research）", hub)
            self.assertIn('rel="canonical" href="https://portal.example.invalid/reports/institutions/bernstein/"', hub)
            self.assertIn("Sanford C. Bernstein", hub)
            self.assertIn("当前共 1 篇", hub)
            self.assertIn("bernstein-ai-view.html", hub)
            collection = graph_node(first_json_ld(hub), "CollectionPage")
            self.assertEqual("Bernstein Research", collection["about"]["name"])

            report = (output / "reports" / "be-report.html").read_text(encoding="utf-8")
            self.assertIn('href="institutions/bernstein/"', report)
            self.assertIn("<title>伯恩斯坦研报：人工智能行业展望 | KC桌面</title>", report)

            shard = json.loads((output / "data" / "report_details" / "be.json").read_text(encoding="utf-8"))
            self.assertEqual("be-report", shard["reports"]["be-report"]["item"]["id"])
            self.assertTrue(shard["reports"]["be-report"]["related"])
            self.assertLessEqual(set(shard["reports"]["be-report"]["item"]), set(builder.PUBLIC_ITEM_KEYS))

            sitemap_pages = (output / "sitemap-pages.xml").read_text(encoding="utf-8")
            self.assertIn("/reports/institutions/bernstein/", sitemap_pages)
            self.assertIn("/reports/institutions/bernstein/", (output / "llms.txt").read_text(encoding="utf-8"))
            self.assertIn("伯恩斯坦研报（Bernstein Research）", (output / "llms-full.txt").read_text(encoding="utf-8"))

    def test_builds_normalized_institution_and_topic_hubs_without_empty_pages(self) -> None:
        for definition in builder.INSTITUTION_HUBS:
            for alias in definition["aliases"]:
                matched = builder.institution_hub_for_values(str(alias))
                self.assertIsNotNone(matched, alias)
                self.assertEqual(definition["slug"], matched["slug"], alias)

        goldman_items = []
        for index in range(105):
            item = sample_item(f"gs-{index:03d}", f"人工智能与半导体 {index:03d}", "2026-07-20", "GS")
            item["bank_name"] = "高盛"
            item["industry"] = "Tech / AI / Semis"
            item["server_modified"] = "2026-07-29T08:00:00Z" if index == 104 else "2026-07-20T08:00:00Z"
            goldman_items.append(item)

        institution_items = []
        for index, definition in enumerate(
            item for item in builder.INSTITUTION_HUBS
            if item["slug"] not in {"goldman-sachs", "hsbc"}
        ):
            item = sample_item(
                f"institution-{index:02d}",
                f"{definition['name_zh']}宏观研究",
                "2026-07-21",
                str(definition["aliases"][-1]),
            )
            item["bank_name"] = definition["name_zh"]
            institution_items.append(item)

        topic_items = []
        for index, definition in enumerate(
            item for item in builder.TOPIC_HUBS
            if item["label"] not in {"Macro / FX / Rates", "Tech / AI / Semis"}
        ):
            item = sample_item(f"topic-{index:02d}", f"{definition['name_zh']}行业展望", "2026-07-22", "MS")
            item["bank_name"] = "摩根士丹利"
            item["industry"] = definition["label"]
            topic_items.append(item)

        unknown = sample_item("unknown-other", "跨学科专题观察", "2026-07-23", "XYZ")
        unknown["bank_name"] = "Arc Research"
        unknown["industry"] = "Other"
        catalog = {
            "updated_at_bjt": "2026-07-30 09:30:00 +0800",
            "items": [*goldman_items, *institution_items, *topic_items, unknown],
        }
        article = {
            "slug": "goldman-ai-view",
            "title": "高盛人工智能行业观察",
            "digest": "Goldman Sachs 对半导体产业链的研究摘要。",
            "content": "<p>AI and semiconductor research.</p>",
            "date": "2026-07-30",
        }

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, catalog, blog_articles=[article])

            goldman_hub = (
                output / "reports" / "institutions" / "goldman-sachs" / "index.html"
            ).read_text(encoding="utf-8")
            self.assertIn("高盛研报（Goldman Sachs）", goldman_hub)
            self.assertIn("当前共 105 篇", goldman_hub)
            self.assertIn("goldman-ai-view.html", goldman_hub)
            self.assertIn('<meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">', goldman_hub)
            self.assertIn('<link rel="alternate" hreflang="zh-Hans"', goldman_hub)
            self.assertIn("仅汇总机构字段命中Goldman Sachs及其别名的公开报告", goldman_hub)
            self.assertIn('<link rel="icon" href="/favicon.svg" type="image/svg+xml">', goldman_hub)
            goldman_schema = first_json_ld(goldman_hub)
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(goldman_schema, "CollectionPage")["dateModified"])
            self.assertEqual(100, graph_node(goldman_schema, "ItemList")["numberOfItems"])
            graph_node(goldman_schema, "BreadcrumbList")

            tech_hub = (
                output / "reports" / "topics" / "tech-ai-semis" / "index.html"
            ).read_text(encoding="utf-8")
            self.assertIn("科技、人工智能与半导体研报（Tech / AI / Semis）", tech_hub)
            self.assertIn("goldman-ai-view.html", tech_hub)
            self.assertIn('<meta name="robots" content="index,follow,max-snippet:-1,max-image-preview:large">', tech_hub)
            self.assertIn('<link rel="alternate" hreflang="x-default"', tech_hub)
            self.assertIn("本页仅索引被归类为 Tech / AI / Semis 的公开报告", tech_hub)
            tech_schema = first_json_ld(tech_hub)
            self.assertEqual(100, graph_node(tech_schema, "ItemList")["numberOfItems"])
            graph_node(tech_schema, "BreadcrumbList")

            known_report = (output / "reports" / "gs-104.html").read_text(encoding="utf-8")
            self.assertIn('href="institutions/goldman-sachs/"', known_report)
            self.assertIn('href="topics/tech-ai-semis/"', known_report)
            unknown_report = (output / "reports" / "unknown-other.html").read_text(encoding="utf-8")
            self.assertIn('href="topics.html#institution-', unknown_report)
            self.assertIn('href="topics.html#topic-', unknown_report)

            navigation = (output / "reports" / "topics.html").read_text(encoding="utf-8")
            self.assertIn('href="institutions/goldman-sachs/"', navigation)
            self.assertIn('href="topics/tech-ai-semis/"', navigation)
            for item in institution_items:
                definition = builder.institution_hub_for_item(item)
                self.assertEqual(
                    definition["slug"] != "jefferies",
                    (output / "reports" / "institutions" / definition["slug"] / "index.html").is_file(),
                    definition["slug"],
                )
            for item in topic_items:
                definition = builder.topic_hub_for_label(item["industry"])
                self.assertTrue(
                    (output / "reports" / "topics" / definition["slug"] / "index.html").is_file(),
                    definition["slug"],
                )
            self.assertFalse((output / "reports" / "institutions" / "hsbc").exists())
            self.assertFalse((output / "reports" / "topics" / "other").exists())

            sitemap_pages = (output / "sitemap-pages.xml").read_text(encoding="utf-8")
            self.assertIn(
                "<loc>https://portal.example.invalid/reports/institutions/goldman-sachs/</loc>\n"
                f"    <lastmod>{builder.SEO_PAGE_TEMPLATE_REVISION_DATE}</lastmod>",
                sitemap_pages,
            )
            self.assertIn("/reports/topics/tech-ai-semis/", sitemap_pages)
            llms = (output / "llms.txt").read_text(encoding="utf-8")
            llms_full = (output / "llms-full.txt").read_text(encoding="utf-8")
            self.assertIn("/reports/institutions/goldman-sachs/", llms)
            self.assertIn("/reports/topics/tech-ai-semis/", llms)
            self.assertIn("高盛研报（Goldman Sachs）", llms_full)
            self.assertIn("科技、人工智能与半导体研报（Tech / AI / Semis）", llms_full)

    def test_indexable_templates_use_favicon_and_policy_sitemap_dates_are_truthful(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, self.catalog)
            generated_pages = [
                output / "reports" / "report-a.html",
                output / "reports" / "index.html",
                output / "reports" / "institutions" / "goldman-sachs" / "index.html",
                output / "reports" / "topics" / "macro-fx-rates" / "index.html",
                output / "reports" / "topics.html",
                output / "about.html",
            ]
            for path in generated_pages:
                self.assertIn(
                    '<link rel="icon" href="/favicon.svg" type="image/svg+xml">',
                    path.read_text(encoding="utf-8"),
                    path.as_posix(),
                )

            sitemap_pages = (output / "sitemap-pages.xml").read_text(encoding="utf-8")
            self.assertIn(
                "<loc>https://portal.example.invalid/terms.html</loc>\n"
                "    <lastmod>2026-12-16</lastmod>",
                sitemap_pages,
            )
            self.assertIn(
                "<loc>https://portal.example.invalid/privacy.html</loc>\n"
                "    <lastmod>2026-12-22</lastmod>",
                sitemap_pages,
            )

        article = {
            "slug": "sample-article",
            "title": "中文研究文章",
            "digest": "摘要",
            "content": "<p>正文</p>",
            "date": "2026-07-30",
            "last_date": "2026-07-30",
            "keywords": [],
        }
        blog_index = builder.render_blog_index([article], "https://portal.example.invalid", date(2026, 7, 27))
        blog_article = builder.render_blog_article(article, "https://portal.example.invalid")
        for page in (blog_index, blog_article):
            self.assertIn('<link rel="icon" href="/favicon.svg" type="image/svg+xml">', page)

    def test_canonical_page_lastmods_share_a_stable_template_floor(self) -> None:
        old_report = sample_item("old-report", "高盛全球利率展望", "2026-07-17")
        old_article = {
            "slug": "goldman-ai-old",
            "legacy_slugs": ["goldman-ai-old-legacy"],
            "title": "高盛人工智能行业观察",
            "digest": "研究观点摘要。",
            "content": "<p>Goldman Sachs AI research.</p>",
            "date": "2026-07-30",
            "last_date": "2026-07-30",
            "keywords": [],
        }
        self.assertEqual("2026-07-17", builder.item_lastmod(old_report))
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, builder.report_page_lastmod(old_report))
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, builder.blog_page_lastmod(old_article))
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, builder.hub_page_lastmod([old_report], [old_article]))

        future_report = dict(old_report, server_modified="2026-10-02T08:00:00Z")
        future_article = dict(old_article, last_date="2026-10-03")
        self.assertEqual("2026-10-02", builder.report_page_lastmod(future_report))
        self.assertEqual("2026-10-03", builder.blog_page_lastmod(future_article))
        self.assertEqual("2026-10-03", builder.hub_page_lastmod([future_report], [future_article]))

        report_page = builder.render_report_seo_page(
            old_report,
            "https://portal.example.invalid",
            "2027-01-15",
        )
        report_schema = first_json_ld(report_page)
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(report_schema, "Report")["dateModified"])
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(report_schema, "WebPage")["dateModified"])

        blog_page = builder.render_blog_article(old_article, "https://portal.example.invalid")
        blog_schema = first_json_ld(blog_page)
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(blog_schema, "BlogPosting")["dateModified"])
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(blog_schema, "WebPage")["dateModified"])

        catalog = {
            "updated_at_bjt": "2027-01-15 09:30:00 +0800",
            "items": [old_report],
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, catalog, blog_articles=[old_article])
            report_url = "https://portal.example.invalid/reports/old-report.html"
            blog_url = "https://portal.example.invalid/blog/goldman-ai-old.html"
            institution_url = "https://portal.example.invalid/reports/institutions/goldman-sachs/"

            report_sitemap = sitemap_lastmods(output / "sitemap-reports-1.xml")
            blog_sitemap = sitemap_lastmods(output / "sitemap-blog-1.xml")
            page_sitemap = sitemap_lastmods(output / "sitemap-pages.xml")
            baidu_sitemap = sitemap_lastmods(output / "sitemap-baidu.xml")
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, report_sitemap[report_url])
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, blog_sitemap[blog_url])
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, page_sitemap[institution_url])
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, baidu_sitemap[report_url])
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, baidu_sitemap[blog_url])

            hub_schema = first_json_ld(
                (output / "reports" / "institutions" / "goldman-sachs" / "index.html").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, graph_node(hub_schema, "CollectionPage")["dateModified"])
            for sitemap in (report_sitemap, blog_sitemap, baidu_sitemap):
                self.assertFalse(any("goldman-ai-old-legacy" in url for url in sitemap))

    def test_blog_articles_link_only_to_controlled_related_hubs(self) -> None:
        goldman_article = {
            "slug": "goldman-ai-view",
            "title": "高盛解读新一轮产业投资",
            "digest": "Goldman Sachs 对资本开支的最新判断。",
            "content": "<p>人工智能、半导体与数据中心仍是重要线索。</p>",
            "date": "2026-07-30",
            "last_date": "2026-07-30",
            "keywords": [],
        }
        goldman_page = builder.render_blog_article(goldman_article, "https://portal.example.invalid")
        self.assertIn(
            '<a href="../reports/institutions/goldman-sachs/">高盛研报（Goldman Sachs）</a>',
            goldman_page,
        )
        # Body-only mentions do not create a principal topic link.
        self.assertNotIn(
            '<a href="../reports/topics/tech-ai-semis/">科技、人工智能与半导体研报（Tech / AI / Semis）</a>',
            goldman_page,
        )
        goldman_about = graph_node(first_json_ld(goldman_page), "BlogPosting")["about"]
        self.assertIsInstance(goldman_about, list)
        self.assertEqual(
            {
                "https://portal.example.invalid/reports/institutions/goldman-sachs/#organization",
                "https://portal.example.invalid/reports/topics/industrials-capex/#topic",
            },
            {entity["@id"] for entity in goldman_about},
        )

        short_code_article = {
            "slug": "short-codes-are-not-entities",
            "title": "MS 与 DB 字段迁移记录",
            "digest": "GS 只是样例缩写，不代表机构来源。",
            "content": "<p>排查 MS、DB、GS、JPM 和 UBS 的字段兼容。</p>",
            "date": "2026-07-30",
            "last_date": "2026-07-30",
            "keywords": [],
        }
        short_code_page = builder.render_blog_article(short_code_article, "https://portal.example.invalid")
        self.assertNotIn("../reports/institutions/", short_code_page)
        short_code_schema = graph_node(first_json_ld(short_code_page), "BlogPosting")
        self.assertNotIn("about", short_code_schema)

        bernstein_article = {
            "slug": "bernstein-view",
            "title": "伯恩斯坦专题观察",
            "digest": "研究观点摘要。",
            "content": "<p>Bernstein Research 行业观察。</p>",
            "date": "2026-07-30",
            "last_date": "2026-07-30",
            "keywords": [],
        }
        bernstein_page = builder.render_blog_article(bernstein_article, "https://portal.example.invalid")
        self.assertIn(
            '<a href="../reports/institutions/bernstein/">伯恩斯坦研报（Bernstein Research）</a>',
            bernstein_page,
        )
        self.assertEqual(
            {
                "@type": "Organization",
                "@id": "https://portal.example.invalid/reports/institutions/bernstein/#organization",
                "name": "Bernstein Research",
                "alternateName": ["伯恩斯坦", "Sanford C. Bernstein"],
            },
            graph_node(first_json_ld(bernstein_page), "BlogPosting")["about"],
        )

    def test_homepage_establishes_the_public_editorial_keyword(self) -> None:
        page = (ROOT / "portal_suite" / "site_src" / "index.html").read_text(encoding="utf-8")
        self.assertIn("<title>KC桌面 | AI 研究</title>", page)
        self.assertIn('<meta name="keywords" content="KC桌面,', page)
        self.assertIn('<meta property="og:site_name" content="KC桌面">', page)
        self.assertIn('"name": "KC桌面"', page)

    def test_landing_pages_get_public_entity_and_language_signals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            shutil.copytree(ROOT / "portal_suite" / "site_src", output, dirs_exist_ok=True)
            builder.build_seo_outputs(output, self.catalog)

            home = (output / "index.html").read_text(encoding="utf-8")
            home_schema = first_json_ld(home)
            website = graph_node(home_schema, "WebSite")
            organization = graph_node(home_schema, "Organization")
            self.assertEqual("zh-Hans", website["inLanguage"])
            self.assertEqual(website["alternateName"], organization["alternateName"])
            self.assertIn(" ", website["alternateName"][0])
            self.assertNotIn("portal", website["alternateName"])
            self.assertIn('href="/cn/"', home)
            self.assertEqual("KC桌面", organization["name"])
            self.assertIn('<html lang="zh-Hans">', home)
            self.assertIn('<span>KC桌面</span>', home)
            self.assertNotIn('<span>Portal Suite</span>', home)
            self.assertIn('href="about.html"', home)

            charts = (output / "charts.html").read_text(encoding="utf-8")
            self.assertIn('<html lang="zh-Hans">', charts)
            self.assertIn('hreflang="zh-Hans"', charts)
            self.assertIn('<meta property="og:site_name" content="KC桌面">', charts)
            self.assertIn('<span>KC桌面</span>', charts)
            self.assertNotIn('<span>Portal Suite</span>', charts)
            self.assertEqual("CollectionPage", graph_node(first_json_ld(charts), "CollectionPage")["@type"])
            graph_node(first_json_ld(charts), "BreadcrumbList")
            self.assertIn('href="about.html"', charts)

            builder.version_assets(output)
            versioned_home = (output / "index.html").read_text(encoding="utf-8")
            self.assertRegex(versioned_home, r'assets/app\.js\?v=[0-9a-f]{8}')
            self.assertNotIn('assets/report-chat.js', versioned_home)
            versioned_research = (output / "research.html").read_text(encoding="utf-8")
            self.assertRegex(versioned_research, r'assets/report-chat\.js\?v=[0-9a-f]{8}')
            self.assertRegex(versioned_home, r'assets/styles\.css\?v=[0-9a-f]{8}')
            versioned_institution = (
                output / "reports" / "institutions" / "goldman-sachs" / "index.html"
            ).read_text(encoding="utf-8")
            self.assertRegex(versioned_institution, r'\.\./\.\./\.\./assets/styles\.css\?v=[0-9a-f]{8}')
            self.assertRegex(versioned_institution, r'\.\./\.\./\.\./assets/analytics\.js\?v=[0-9a-f]{8}')

    def test_public_pages_keep_requests_and_allow_only_public_account_mailbox(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            shutil.copytree(ROOT / "portal_suite" / "site_src", output, dirs_exist_ok=True)
            builder.build_seo_outputs(output, self.catalog)

            index = (output / "index.html").read_text(encoding="utf-8")
            about = (output / "about.html").read_text(encoding="utf-8")
            llms = (output / "llms.txt").read_text(encoding="utf-8")
            self.assertIn("?request=membership", index)
            self.assertIn("?request=membership", about)
            self.assertIn("?request=access", llms)
            builder.assert_no_public_mail_client_actions(output)
            approved = output / "public-contact.html"
            approved.write_text('<a href="mailto:info@kcdesk.com">开通账号联系 info@kcdesk.com</a>', encoding="utf-8")
            builder.assert_no_public_mail_client_actions(output)
            approved.write_text('<a href="mailto:info@kcdesk.com?cc=owner@example.invalid">Email</a>', encoding="utf-8")
            with self.assertRaisesRegex(RuntimeError, "public-contact.html"):
                builder.assert_no_public_mail_client_actions(output)
            approved.write_text('<p>开通账号联系 info@kcdesk.com</p>', encoding="utf-8")

            bad_page = output / "legacy-mail-action.html"
            for address in ("owner@example.invalid", "private.fixture@gmail.com"):
                bad_page.write_text(f'<a href="mailto:{address}">Email</a>', encoding="utf-8")
                with self.assertRaisesRegex(RuntimeError, "legacy-mail-action.html"):
                    builder.assert_no_public_mail_client_actions(output)

    def test_static_report_has_canonical_schema_and_related_links(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, self.catalog)
            page = (output / "reports" / "report-a.html").read_text(encoding="utf-8")
            self.assertIn('<html lang="zh-Hans">', page)
            self.assertIn('<link rel="canonical" href="https://portal.example.invalid/reports/report-a.html">', page)
            schema = first_json_ld(page)
            report = graph_node(schema, "Report")
            webpage = graph_node(schema, "WebPage")
            graph_node(schema, "BreadcrumbList")
            self.assertEqual("Goldman Sachs", report["publisher"]["name"])
            self.assertIn("高盛", report["publisher"]["alternateName"])
            self.assertIn("GS", report["publisher"]["alternateName"])
            self.assertEqual("KC桌面", report["sdPublisher"]["name"])
            self.assertEqual("1-18", report["pagination"])
            self.assertNotIn("author", report)
            self.assertNotIn("copyrightHolder", report)
            self.assertNotIn("datePublished", report)
            self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, report["dateModified"])
            self.assertTrue(webpage["isAccessibleForFree"])
            self.assertFalse(report["isAccessibleForFree"])
            self.assertIn(f">{report['abstract']}</p>", page)
            self.assertIn("核心信息（可引用）", page)
            self.assertIn("相关报告", page)
            self.assertIn("不是底层报告的作者或出版方", page)
            self.assertIn("收录日期：2026-07-17", page)
            self.assertNotIn("发布日期", page)
            self.assertNotIn("发布了《", page)
            self.assertIn('../assets/contact.js', page)
            self.assertIn('href="../report.html?id=report-a&amp;request=access"', page)
            self.assertNotIn("mailto:", page.lower())
            self.assertNotIn("password=", page)

    def test_report_access_link_retains_report_context_on_existing_noindex_detail_route(self) -> None:
        report_id = "3ba2800919bd211d1c5975ae"
        for available in (True, False):
            with self.subTest(available=available):
                item = sample_item(report_id, "报告访问上下文", "2026-07-17")
                item.update(available=available, pdf_archived=not available)
                page = builder.render_report_seo_page(item, "https://portal.example.invalid", "2026-11-23")
                self.assertIn(f'<noscript><p>启用 JavaScript 后可<a href="../report.html?id={report_id}&amp;request=membership" rel="nofollow">', page)
                match = re.search(r'<a href="([^"]+)">申请报告访问</a>', page)
                self.assertIsNotNone(match)
                link = urlsplit(unescape(match.group(1)))
                self.assertEqual("../report.html", link.path)
                self.assertEqual({"id": [report_id], "request": ["access"]}, parse_qs(link.query))
                self.assertEqual("", link.netloc)
                canonical = f"https://portal.example.invalid/reports/{report_id}.html"
                self.assertIn(f'<link rel="canonical" href="{canonical}">', page)
                self.assertIn("<h1>报告访问上下文</h1>", page)
                self.assertIn("收录日期：2026-07-17", page)
                report = graph_node(first_json_ld(page), "Report")
                self.assertEqual(canonical, report["url"])
                self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, report["dateModified"])
                self.assertNotIn("datePublished", report)
        detail = (ROOT / "portal_suite/site_src/report.html").read_text(encoding="utf-8")
        self.assertIn('name="robots" content="noindex,follow,noarchive,max-image-preview:none"', detail)

    def test_text_only_static_report_links_to_a_complete_prefilled_home_search(self) -> None:
        long_title = "A" * 90 + "END"
        item = sample_item("text-only-report", long_title, "2026-07-17")
        item["available"] = False
        item["pdf_archived"] = True
        page = builder.render_report_seo_page(
            item,
            "https://portal.example.invalid",
            "2026-07-18",
        )

        self.assertIn('class="text-only-search-guidance"', page)
        self.assertIn("约 90%", page)
        self.assertIn("完整标题", page)
        self.assertIn("“其他报告”等板块", page)
        self.assertIn("在首页搜索同名报告", page)
        self.assertIn(f'href="../?q={long_title}"', page)
        self.assertNotIn(">检索相关报告</a>", page)

        available_page = builder.render_report_seo_page(
            sample_item("available-report", "可下载报告", "2026-07-17"),
            "https://portal.example.invalid",
            "2026-07-18",
        )
        self.assertNotIn('class="text-only-search-guidance"', available_page)
        self.assertIn(">检索相关报告</a>", available_page)

    def test_report_schema_only_uses_explicit_published_at(self) -> None:
        item = sample_item("verified-date", "明确出版日期的报告", "2026-07-17")
        item["published_at"] = "2026-07-12T16:30:00+08:00"
        page = builder.render_report_seo_page(item, "https://portal.example.invalid", "2026-07-18")
        report = graph_node(first_json_ld(page), "Report")
        self.assertEqual("2026-07-12", report["datePublished"])
        self.assertEqual(builder.SEO_PAGE_TEMPLATE_REVISION_DATE, report["dateModified"])
        self.assertIn("收录日期：2026-07-17", page)

        item["published_at"] = "2026-99-42"
        invalid_report = graph_node(
            first_json_ld(builder.render_report_seo_page(item, "https://portal.example.invalid", "2026-07-18")),
            "Report",
        )
        self.assertNotIn("datePublished", invalid_report)

    def test_infers_all_browser_industries_from_chinese_titles(self) -> None:
        cases = [
            ("Macro / FX / Rates", "全球宏观与汇率展望"),
            ("Equity Strategy", "中国股票策略与估值展望"),
            ("Tech / AI / Semis", "人工智能与半导体产业链"),
            ("Internet / Media", "互联网媒体与电商趋势"),
            ("Autos / EV / Batteries", "新能源汽车与锂电池"),
            ("Energy / Utilities", "原油与公用事业展望"),
            ("Metals / Mining", "铜与铁矿石供需"),
            ("Healthcare / Biotech", "生物科技与医疗器械"),
            ("Consumer / Retail", "奢侈品零售趋势"),
            ("Banks / Financials", "银行与保险业观察"),
            ("Real Estate", "房地产与住房市场"),
            ("Industrials / Capex", "航空航天与资本开支"),
            ("Policy / Geopolitics", "地缘政治与关税政策"),
            ("ESG / Climate", "气候与碳中和路线图"),
        ]
        inferred_items = []
        for index, (expected, title_zh) in enumerate(cases):
            item = sample_item(f"inferred-{index:02d}", title_zh, "2026-07-17")
            item.pop("industry")
            self.assertEqual(expected, builder.item_industry(item))
            inferred_items.append(item)

        fallback = sample_item("inferred-other", "跨学科专题观察", "2026-07-17")
        fallback.pop("industry")
        self.assertEqual("Other", builder.item_industry(fallback))
        inferred_items.append(fallback)

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(
                output,
                {"updated_at_bjt": "2026-07-17 09:30:00 +0800", "items": inferred_items},
            )
            topic_hub = (output / "reports" / "topics.html").read_text(encoding="utf-8")
            for expected, _ in cases:
                self.assertIn(builder.stable_section_anchor("topic", expected), topic_hub)
            tech_page = (output / "reports" / "inferred-02.html").read_text(encoding="utf-8")
            self.assertIn(">Tech / AI / Semis</a>", tech_page)

    def test_report_collection_is_paginated_with_self_canonicals_and_sitemap_urls(self) -> None:
        catalog = {
            "updated_at_bjt": "2026-07-17 09:30:00 +0800",
            "items": [
                sample_item(f"report-{index:03d}", f"全球研究 {index:03d}", "2026-07-17")
                for index in range(405)
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            builder.build_seo_outputs(output, catalog)

            pages = [
                (output / "reports" / "index.html").read_text(encoding="utf-8"),
                (output / "reports" / "page-2.html").read_text(encoding="utf-8"),
                (output / "reports" / "page-3.html").read_text(encoding="utf-8"),
            ]
            expected_canonicals = [
                "https://portal.example.invalid/reports/",
                "https://portal.example.invalid/reports/page-2.html",
                "https://portal.example.invalid/reports/page-3.html",
            ]
            expected_counts = [200, 200, 5]
            for page, canonical, expected_count in zip(pages, expected_canonicals, expected_counts):
                self.assertIn(f'<link rel="canonical" href="{canonical}">', page)
                self.assertIn('<link rel="icon" href="/favicon.svg" type="image/svg+xml">', page)
                report_list = re.search(r'<ul class="seo-report-index">(.*?)</ul>', page, flags=re.S)
                self.assertIsNotNone(report_list)
                self.assertEqual(expected_count, report_list.group(1).count("<li>"))
            self.assertIn('href="page-2.html" rel="next"', pages[0])
            self.assertIn('href="./" rel="prev"', pages[1])
            self.assertIn('href="page-3.html" rel="next"', pages[1])
            self.assertIn('href="page-2.html" rel="prev"', pages[2])

            sitemap_pages = (output / "sitemap-pages.xml").read_text(encoding="utf-8")
            for canonical in expected_canonicals:
                self.assertIn(canonical, sitemap_pages)
            topic_hub = (output / "reports" / "topics.html").read_text(encoding="utf-8")
            self.assertIn(builder.stable_section_anchor("institution", "Goldman Sachs · 高盛"), topic_hub)
            self.assertTrue((output / "about.html").is_file())

    def test_report_schema_does_not_invent_an_unknown_publisher(self) -> None:
        item = sample_item("unknown-source", "来源待核验的报告", "2026-07-17")
        item.pop("bank_code")
        item.pop("bank_name")
        page = builder.render_report_seo_page(item, "https://portal.example.invalid", "2026-07-17")
        report = graph_node(first_json_ld(page), "Report")
        self.assertNotIn("publisher", report)
        self.assertEqual([{"@type": "Thing", "name": "Macro / FX / Rates"}], report["about"])

    def test_catalog_preview_is_newest_40_and_uses_only_public_fields(self) -> None:
        items = []
        for index in range(45):
            item = sample_item(f"report-{index:02d}", f"报告 {index:02d}", "2026-07-17")
            item["server_modified"] = f"2026-07-17T08:{index:02d}:00Z"
            item["archive_reason"] = "internal-only"
            items.append(item)
        preview = builder.public_catalog_preview({
            "schema_version": 7,
            "updated_at_bjt": "2026-07-17 09:30:00 +0800",
            "items": items,
            "storage": {"private": True},
        })

        self.assertEqual(1, preview["schema_version"])
        self.assertEqual(40, preview["item_count"])
        self.assertEqual(45, preview["total_item_count"])
        self.assertEqual("report-44", preview["items"][0]["id"])
        self.assertEqual("report-05", preview["items"][-1]["id"])
        self.assertNotIn("storage", preview)
        for item in preview["items"]:
            self.assertLessEqual(set(item), set(builder.PUBLIC_ITEM_KEYS))
            self.assertNotIn("archive_reason", item)

    def test_dynamic_private_pages_are_noindex(self) -> None:
        for name in ("report.html", "doc.html", "delivery.html", "newsfeed.html"):
            page = (ROOT / "portal_suite" / "site_src" / name).read_text(encoding="utf-8")
            self.assertIn('content="noindex,', page)


class IndexNowTests(unittest.TestCase):
    def test_changed_urls_only_include_canonical_public_pages(self) -> None:
        previous = {
            "items": [
                sample_item("report-a", "全球利率与汇率展望", "2026-07-17"),
                sample_item("report-b", "旧标题", "2026-07-16"),
            ]
        }
        current = {
            "updated_at_bjt": "2026-07-17 09:30:00 +0800",
            "items": [
                sample_item("report-a", "全球利率与汇率展望", "2026-07-17"),
                sample_item("report-b", "新标题", "2026-07-16"),
                sample_item("report-c", "新增报告", "2026-07-17"),
            ],
        }
        urls = indexnow.changed_urls(current, previous, "https://portal.example.invalid", 3)
        self.assertIn("https://portal.example.invalid/reports/report-b.html", urls)
        self.assertIn("https://portal.example.invalid/reports/report-c.html", urls)
        self.assertIn("https://portal.example.invalid/reports/institutions/bernstein/", urls)
        self.assertIn("https://portal.example.invalid/blog/", urls)
        self.assertNotIn("https://portal.example.invalid/reports/report-a.html", urls)
        self.assertTrue(all("password=" not in url and "source=" not in url for url in urls))

    def test_public_site_urls_include_blog_articles_and_aggregates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "blog").mkdir()
            (root / "reports").mkdir()
            (root / "blog" / "index.html").write_text("blog", encoding="utf-8")
            (root / "blog" / "page-2.html").write_text("page", encoding="utf-8")
            (root / "blog" / "伯恩斯坦观察.html").write_text("article", encoding="utf-8")
            (root / "reports" / "topics.html").write_text("topics", encoding="utf-8")
            urls = indexnow.discover_public_site_urls(root, "https://portal.example.invalid")
        self.assertIn("https://portal.example.invalid/blog/", urls)
        self.assertIn("https://portal.example.invalid/blog/page-2.html", urls)
        self.assertIn(
            "https://portal.example.invalid/blog/%E4%BC%AF%E6%81%A9%E6%96%AF%E5%9D%A6%E8%A7%82%E5%AF%9F.html",
            urls,
        )
        self.assertIn("https://portal.example.invalid/reports/topics.html", urls)

    def test_previous_catalogs_are_merged_before_diffing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "live.json"
            second = root / "archive.json"
            first.write_text(json.dumps({"items": [sample_item("live", "Live", "2026-07-17")]}), encoding="utf-8")
            second.write_text(json.dumps({"items": [sample_item("archive", "Archive", "2026-07-16")]}), encoding="utf-8")
            merged = indexnow.merge_catalogs([first, second])
        self.assertEqual({"live", "archive"}, set(indexnow.item_map(merged)))

    def test_indexnow_dry_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            catalog_path = Path(directory) / "catalog.json"
            catalog_path.write_text(json.dumps({"items": []}), encoding="utf-8")
            old_argv = sys.argv
            try:
                sys.argv = ["submit_portal_indexnow.py", "--catalog", str(catalog_path), "--dry-run"]
                self.assertEqual(indexnow.main(), 0)
            finally:
                sys.argv = old_argv


# Frozen pre-optimization implementations independently pin ordering and text.
def legacy_blog_institution_alias_matches(value: str, alias: str) -> bool:
    """Match editorial text without treating short bank codes as entities."""
    normalized_value = builder.normalize_search_text(value)
    normalized_alias = builder.normalize_search_text(alias)
    if not normalized_value or not normalized_alias:
        return False
    if normalized_alias.isascii():
        # GS / MS / DB and similar codes are useful in structured catalog
        # fields, but are too ambiguous in long-form editorial text. Full
        # Latin names must still occupy complete normalized word boundaries.
        if len(normalized_alias.replace(" ", "")) <= 4:
            return False
        return f" {normalized_alias} " in f" {normalized_value} "
    return normalized_alias in normalized_value


def legacy_blog_related_institution_hubs(
    title: str,
    digest: str,
    content_text: str,
) -> list[dict[str, Any]]:
    """Return up to four controlled institution hubs ranked by field prominence."""
    fields = (title, digest, content_text)
    matches: list[tuple[int, int, dict[str, Any]]] = []
    for definition_index, definition in enumerate(builder.INSTITUTION_HUBS):
        if definition["slug"] == "jefferies":
            continue
        field_index = next(
            (
                index
                for index, value in enumerate(fields)
                if any(
                    legacy_blog_institution_alias_matches(value, str(alias))
                    for alias in definition["aliases"]
                )
            ),
            None,
        )
        if field_index is not None:
            matches.append((field_index, definition_index, definition))
    matches.sort(key=lambda row: (row[0], row[1]))
    return [definition for _, _, definition in matches[:4]]


def legacy_build_related_reports(items: list[dict[str, Any]], limit: int = 6) -> dict[str, list[dict[str, Any]]]:
    sorted_items = sorted(
        items,
        key=lambda item: (builder.item_lastmod(item), builder.sort_date_value(str(item.get("date_folder") or ""))),
        reverse=True,
    )
    institution_buckets: dict[str, list[dict[str, Any]]] = {}
    industry_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in sorted_items:
        institution_buckets.setdefault(builder.normalize_search_text(builder.item_institution(item)), []).append(item)
        industry_buckets.setdefault(builder.normalize_search_text(builder.item_industry(item)), []).append(item)

    related: dict[str, list[dict[str, Any]]] = {}
    for item in sorted_items:
        report_id = str(item.get("id") or "")
        candidates: dict[str, dict[str, Any]] = {}
        institution_key = builder.normalize_search_text(builder.item_institution(item))
        industry_key = builder.normalize_search_text(builder.item_industry(item))
        for candidate in institution_buckets.get(institution_key, [])[:40]:
            candidate_id = str(candidate.get("id") or "")
            if candidate_id and candidate_id != report_id:
                candidates[candidate_id] = candidate
        for candidate in industry_buckets.get(industry_key, [])[:40]:
            candidate_id = str(candidate.get("id") or "")
            if candidate_id and candidate_id != report_id:
                candidates[candidate_id] = candidate

        def relation_key(candidate: dict[str, Any]) -> tuple[int, int, str]:
            score = 0
            if builder.normalize_search_text(builder.item_institution(candidate)) == institution_key:
                score += 4
            if builder.normalize_search_text(builder.item_industry(candidate)) == industry_key:
                score += 3
            if candidate.get("available") and not candidate.get("pdf_archived"):
                score += 1
            return score, builder.sort_date_value(str(candidate.get("date_folder") or "")), builder.item_lastmod(candidate)

        related[report_id] = sorted(candidates.values(), key=relation_key, reverse=True)[:limit]
    return related


class BuildPerformanceParityTests(unittest.TestCase):
    def test_related_report_metadata_is_computed_once_with_stable_ties_and_windows(self) -> None:
        items = [sample_item(f"report-{index:03d}", "宏观策略", "2026-07-17") for index in range(85)]
        for index, item in enumerate(items):
            item["industry"] = "Tech / AI / Semis" if index % 3 else "Macro / FX / Rates"
            item["available"] = index % 2 == 0
            item["pdf_archived"] = index % 5 == 0
        # Equal IDs can carry distinct metadata. Preserve object selection and
        # insertion-order tie breaking, including the first-40 bucket boundary.
        items.append({**items[0], "bank_code": "MS", "bank_name": "摩根士丹利", "date_folder": "2026-07-16"})
        expected = legacy_build_related_reports(items)
        with mock.patch.object(builder, "item_institution", wraps=builder.item_institution) as institution, \
                mock.patch.object(builder, "item_industry", wraps=builder.item_industry) as industry, \
                mock.patch.object(builder, "item_lastmod", wraps=builder.item_lastmod) as lastmod:
            actual = builder.build_related_reports(items)
        self.assertEqual(json.dumps(actual, ensure_ascii=False), json.dumps(expected, ensure_ascii=False))
        self.assertEqual(institution.call_count, len(items))
        self.assertEqual(industry.call_count, len(items))
        self.assertEqual(lastmod.call_count, len(items))
        for limit in (0, 1, 9):
            self.assertEqual(builder.build_related_reports(items, limit), legacy_build_related_reports(items, limit))

    def test_blog_normalizes_each_field_once_and_preserves_alias_boundaries(self) -> None:
        cases = [
            ("Goldman Sachs outlook", "摩根士丹利", "高盛 摩根大通 UBS Research Bernstein Research"),
            ("ＳＡＮＦＯＲＤ Ｃ． ＢＥＲＮＳＴＥＩＮ", "", "The UBS view and DB, MS, GS codes are not entity names."),
            ("", "", "unrelated goldman sachsville microsystems 雨天与报告正文"),
            ("", "", ""),
        ]
        for fields in cases:
            with self.subTest(fields=fields):
                expected = legacy_blog_related_institution_hubs(*fields)
                with mock.patch.object(builder, "normalize_search_text", wraps=builder.normalize_search_text) as normalize:
                    actual = builder.blog_related_institution_hubs(*fields)
                self.assertEqual(actual, expected)
                self.assertEqual(normalize.call_count, 3 + sum(len(row["aliases"]) for row in builder.INSTITUTION_HUBS if row["slug"] != "jefferies"))

    def test_real_catalog_recommendations_are_deterministic_and_blog_alias_contract_is_stable(self) -> None:
        items = []
        for name in ("catalog", "history_catalog", "archive_catalog"):
            items.extend(json.loads((ROOT / "portal_suite/data" / f"{name}.json").read_text())["items"])
        reports = items[::max(1, len(items) // 300)][:300]
        self.assertEqual(len(reports), 300)
        # Entity-aware relevance intentionally changes the previous catalogue
        # ordering. Keep determinism, bounds and membership as independent
        # invariants; the synthetic test above still checks legacy fallback.
        actual = builder.build_related_reports(reports)
        self.assertEqual(actual, builder.build_related_reports(reports))
        ids = {str(row["id"]) for row in reports}
        for report_id, related in actual.items():
            related_ids = [str(row["id"]) for row in related]
            self.assertLessEqual(len(related_ids), 6)
            self.assertEqual(len(related_ids), len(set(related_ids)))
            self.assertNotIn(report_id, related_ids)
            self.assertTrue(set(related_ids).issubset(ids))
        paths = sorted((ROOT / "portal_suite/data/blog_archive").glob("*/*.json"))
        articles = [json.loads(path.read_text()) for path in paths[::max(1, len(paths) // 30)][:30]]
        self.assertEqual(len(articles), 30)
        for article in articles:
            with self.subTest(slug=article["slug"]):
                actual = builder.render_blog_article(article, builder.SITE_BASE_URL)
                with mock.patch.object(builder, "blog_related_institution_hubs", legacy_blog_related_institution_hubs):
                    expected = builder.render_blog_article(article, builder.SITE_BASE_URL)
                self.assertEqual(actual.encode("utf-8"), expected.encode("utf-8"))


if __name__ == "__main__":
    unittest.main()
