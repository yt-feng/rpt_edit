#!/usr/bin/env python3
"""Offline regression contracts for source-grounded discovery improvements."""
from __future__ import annotations

from argparse import Namespace
from copy import deepcopy
from datetime import date
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
from unittest import mock
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import portal_discovery_quality as quality
import build_portal_suite_site as builder
import translate_portal_titles as titles
import audit_portal_seo_live as audit

BASE = builder.SITE_BASE_URL


def report(report_id='report-a', **extra):
    return {'id': report_id, 'title': 'BofA-Micron (MU.US)-Memory outlook-260922',
            'filename': 'BofA-Micron (MU.US)-Memory outlook-260922.pdf',
            'title_zh': '美银：美光存储器研究', 'bank_code': 'BofA', 'bank_name': 'Bank of America',
            'industry': 'Tech / AI / Semis', 'date_folder': '260922',
            'server_modified': '2026-09-22T08:00:00Z', 'page_count': 12,
            'available': True, 'pdf_archived': False, **extra}


def article(**extra):
    return {'slug': '20260923-0123456789abcdef', 'title': '美银：美光存储器研究解读',
            'digest': '本文梳理存储器需求的研究口径。',
            'content': '<p>本文梳理存储器需求的研究口径。</p><p>Original report: '
                       'BofA-Micron (MU.US)-Memory outlook-260922</p>',
            'date': '2026-09-23', 'last_date': '2026-09-23', 'author': 'KC桌面',
            'source': 'root', 'origins': [{'source': 'root', 'date': '2026-09-23'}], **extra}


def nodes(html):
    found = re.search(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)
    schema = json.loads(found[1])
    return {node['@type']: node for node in schema.get('@graph', [schema])}


class CoverReferenceTests(unittest.TestCase):
    def setUp(self):
        self.record = report('a' * 24, first_seen_at_bjt='2027-01-02 01:23:45 +0800',
                             date_folder='270102', bank_code='AB',
                             title='AB-North Tools (NT.US): Unit shipments and product mix-270102',
                             title_zh='北方工具（NT.US）出货量与产品组合-270102')
        self.head = 'North Tools (NT.US): Unit shipments and product mix'
        self.body = 'Team\n' + self.head.replace(' Unit', '\nUnit') + '\n1 January 2027 | 9:28AM HKT\n'

    def test_match_wrapped_titles_and_dated_cover_only(self):
        result = quality.cover_reference(self.record, self.body + 'Contact\nPrivate text\n')
        self.assertEqual(result, {'cover_title': self.head, 'published_at': '2027-01-01'})
        for raw in ['1 January 2027', 'January 1, 2027', 'Jan 1', '3 January 2027 | 8:01AM HKT',
                    '31 February 2026 | 8:01AM HKT', 'December 1, 2026 55:00 PM GMT']:
            self.assertEqual(quality.cover_reference(self.record, self.head + '\n' + raw),
                             {'cover_title': self.head})
        self.assertNotIn('published_at', quality.cover_reference(self.record, self.body + '2 January 2027 | 9:29AM HKT'))
        self.assertNotIn('published_at', quality.cover_reference(dict(self.record, published_at='2026-12-31'), self.body))
        for text in ['', 'Untitled', 'Client copy\n', self.body.replace('North', 'South'),
                     self.body.replace('NT.US', 'XX.US'), self.body.replace('shipments', 'prices')]:
            self.assertEqual(quality.cover_reference(self.record, text), {})

    def test_exact_or_single_ticker_and_numbered_editions_only(self):
        text = 'Regional Equity Research\n1 January 2027\nResearch team\nNorth Tools\nUnit shipments and product mix'
        self.assertEqual(quality.cover_reference(self.record, text),
                         {'cover_title': 'North Tools Unit shipments and product mix', 'published_at': '2027-01-01'})
        issue = dict(self.record, title='AB-Industry2027 Tool Almanac Volume 2 Logistics, Orders, Machinery-270102')
        volume = '2027 Tool Almanac\nVolume 2: Logistics, Orders & Machinery'
        self.assertEqual(quality.cover_reference(issue, volume + '\nResearch staff\nJanuary 1, 2027 10:00 PM GMT'),
                         {'cover_title': volume.replace('\n', ' '), 'published_at': '2027-01-01'})
        for other in [volume.replace('Volume 2', 'Volume 3'), volume.replace('2027', '2026'),
                      volume.replace('Logistics, Orders', 'Private subscriber'),
                      volume.replace('Orders', 'orders@example.invalid')]:
            self.assertEqual(quality.cover_reference(issue, other), {})

    def test_new_page_gives_the_source_once_without_changing_access(self):
        row = dict(self.record, cover_title=self.head, published_at='2027-01-01')
        page = builder.render_report_seo_page(row, BASE, '2027-01-02')
        schema = nodes(page)['Report']
        self.assertEqual(schema['alternateName'], self.head)
        self.assertEqual(schema['datePublished'], '2027-01-01')
        self.assertIn(self.head, schema['abstract'])
        self.assertIn('2027-01-01 发布', schema['abstract'])
        self.assertIn('收录日期为2027-01-02', schema['abstract'])
        self.assertIn('12页', schema['abstract'])
        self.assertIn(schema['abstract'], page.split('<main')[1])
        self.assertEqual(page.split('<main')[1].count(self.head), 1)
        self.assertNotIn('核心信息（可引用）', page)
        self.assertIn('2027-01-01', nodes(page)['WebPage']['name'])
        self.assertNotIn('2027-01-02', nodes(page)['WebPage']['name'])
        self.assertIn('data-detail-entry="1"', page)
        self.assertIn('report.html?id=' + row['id'], page)
        self.assertFalse(schema['isAccessibleForFree'])
        public = builder.public_catalog_item(dict(row, private_first_page='unpublished', r2_key='private'))
        self.assertEqual(public['cover_title'], self.head)
        self.assertNotIn('unpublished', str(public))
        self.assertNotIn('cover_title', builder.public_catalog_item(dict(row, cover_title='private unrelated text')))
        for value in ['2027-01-01 23:59:59 +0800', '', '2027-02-30 01:02:03 +0800']:
            old = dict(self.record, first_seen_at_bjt=value)
            self.assertEqual(quality.cover_reference(old, self.body), {})
            legacy = builder.render_report_seo_page(old, BASE, '2027-02-28')
            self.assertIn('核心信息（可引用）', legacy)
            self.assertNotIn('datePublished', nodes(legacy)['Report'])

    def test_date_and_filename_never_stand_in_for_an_unverified_publication(self):
        page = builder.render_report_seo_page(self.record, BASE, '2027-01-02')
        schema = nodes(page)
        self.assertNotIn('datePublished', schema['Report'])
        self.assertIn('收录日期为2027-01-02', schema['Report']['abstract'])
        self.assertNotIn('发布', schema['Report']['abstract'])
        self.assertNotIn('2027-01-02', schema['WebPage']['name'])
        self.assertIn('文件名', page)
        self.assertNotIn('核心信息（可引用）', page)
        private = dict(self.record, available=False, pdf_archived=True)
        legacy = builder.render_report_seo_page(private, BASE, '2027-01-02')
        self.assertNotIn('data-detail-entry="1"', legacy)
        self.assertNotIn('PDF可用', legacy)

    def test_single_page_title_normalizes_only_source_supported_terms(self):
        item = dict(self.record, title='AB-Chip maker: Advanced Packaging demand-270102',
                    title_zh='芯片企业高级包装需求-270102')
        self.assertIn('先进封装', builder.report_browser_title(item))
        self.assertNotIn('高级包装', builder.item_display_title(item))
        self.assertIn('高级包装', builder.item_display_title(dict(item, title='Luxury goods: Advanced packaging-270102')))
        self.assertIn('高级包装', builder.item_display_title(dict(item, first_seen_at_bjt='2026-12-31 13:00:00 +0800')))
        self.assertIn('收录日期为2026-12-28', builder.report_citable_summary(dict(item, date_folder='261228')))

    def test_future_reading_uses_a_dated_sentence_and_the_same_primary_source(self):
        title = '北方工具出货量同比提高12%'
        sentence = '2026年三季度，北方工具在亚洲的出货量同比提高12%。'
        item = dict(self.record, cover_title=self.head, published_at='2027-01-01')
        story = article(slug='20270102-' + 'b'*16, title=title, date='2027-01-02',
                        digest=title + '，关注新产品。', content='<p>' + sentence + '更多分析见下文。</p>',
                        source_binding=quality.ISSUE_BINDING, _source_status='matched',
                        source_report_id=item['id'], _source_report=item)
        page = builder.render_blog_article(story, BASE)
        data = nodes(page)['BlogPosting']
        self.assertEqual(data['citation']['name'], self.head)
        self.assertEqual(data['citation']['datePublished'], '2027-01-01')
        self.assertIn(sentence, data['description'])
        self.assertIn(sentence, builder.render_report_article_links([story], BASE))
        self.assertIn(story['content'], page)
        self.assertEqual(builder.reading_excerpt(story), sentence)
        for changes in (dict(date='2027-01-01'), dict(source_binding=''), dict(_source_status='ambiguous'),
                        dict(source_report_id='c'*24), dict(bbg_script=True),
                        dict(content='<p>编辑评论</p><p>'+sentence+'</p>'),
                        dict(content='<p>2026年三季度，其他企业在欧洲的出货量同比提高18%。</p>'),
                        dict(content='<p>2026年三季度，其他企业在欧洲的销售额同比增长12%。</p>'),
                        dict(content='<p>北方工具在亚洲的出货量同比提高12%。</p>'),
                        dict(content='<p>'+sentence[:-1]+'</p>'),
                        dict(content='<p hidden>'+sentence+'</p>'),
                        dict(content='<script>'+sentence+'</script>')):
            self.assertEqual(builder.reading_excerpt(dict(story, **changes)), story['digest'])


class PublicEntryTests(unittest.TestCase):
    def test_browser_titles_preserve_the_source_and_distinguish_interpretations(self):
        item = report(title_zh='美银-美光存储器研究-260922')
        row, = builder.prepare_blog_discovery([article()], [item])
        for page, prefix in [
            (builder.render_report_seo_page(item, BASE, '2026-09-23', []), '美银研报：美光（MU.US）存储器研究（2026-09-22）'),
            (builder.render_blog_article(row, BASE), '美银研报解读：美光（MU.US）存储器研究解读'),
        ]:
            name = nodes(page)['WebPage']['name']
            self.assertTrue(name.startswith(prefix), name)
            self.assertIn(f"<title>{name}</title>", page)
            self.assertIn(f'property="og:title" content="{name}"', page)
            self.assertIn(f'name="twitter:title" content="{name}"', page)
            self.assertEqual(name.count(builder.BLOG_PUBLIC_BRAND), 1)
        schema = nodes(builder.render_report_seo_page(item, BASE, '2026-09-23', []))['Report']
        self.assertEqual(schema['name'], item['title_zh'])
        self.assertEqual(schema['alternateName'], item['title'])
        self.assertNotIn("datePublished", schema)
        self.assertEqual(builder.reading_browser_title(article()), builder.blog_public_title(article()['title']))
        self.assertIn("260932", quality.search_subject("芯片-260932", "Memory-260932", issue=True))
        self.assertNotIn("MU.US", quality.search_subject("美光", "Memory-260932", issue=True))
        self.assertIn("台积电（TSMC）", quality.search_subject("台积电", "GS-TSMC-260930", issue=True))

    def test_library_includes_only_visible_canonical_pairs_and_real_search(self):
        item = report()
        posts = [article(), article(slug='unmatched', title='Do not pair', content='No source here')]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            builder.build_seo_outputs(root, {"items": [item]}, blog_articles=posts)
            body = (root / 'cn/index.html').read_text()
            self.assertIn(f'rel="canonical" href="{BASE.rstrip("/")}/cn/"', body)
            self.assertIn('method="get" action="/"', body)
            self.assertIn('name="q"', body)
            self.assertIn('src="/assets/analytics.js"', body)
            self.assertIn('/reports/report-a.html', body)
            self.assertIn(f'/blog/{article()["slug"]}.html', body)
            self.assertIn(item['title'], body)
            self.assertIn('<a class="library-original"', body)
            self.assertIn('<span>原研报</span>', body)
            self.assertIn('href="/about.html"', body.split('<footer', 1)[1])
            self.assertNotIn('library-info', body)
            self.assertNotIn('点击“原研报”', body)
            self.assertNotIn('点标题看', body)
            self.assertNotIn('？</h2>', body)
            self.assertNotIn("Do not pair", body)
            self.assertEqual(nodes(body)['CollectionPage']['mainEntity']['numberOfItems'], 1)
            for path in ('llms.txt', 'llms-full.txt', 'sitemap-pages.xml', 'about.html', 'reports/index.html'):
                self.assertIn('/cn/', (root/path).read_text())
            self.assertNotIn('/reports/report-a.html',
                             builder.render_reading_library([], builder.prepare_blog_discovery(posts, [item]),
                                                            [], [], BASE, '2026-09-23'))

    def test_compare_recent_editions_by_both_subject_and_original_issuer(self):
        def edition(n, original, **extra):
            item = report(str(n)*24, bank_name="美银", title="BofA-"+original,
                          title_zh="美银-存储设备："+str(n), page_count=n*10,
                          date_folder=f"26120{n}",first_seen_at_bjt=f"2026-12-0{n} 15:00:00 +0800")
            item.update(extra)
            return item
        a = edition(1, "Storage Equipment 2027 Outlook & Assumptions")
        b = edition(2, "Storage Equipment Orders")
        c = edition(3, "Storage Equipment2027 Volume 2", title_zh="美银-存储设备2027年第二卷")
        entries = [a,b,c]
        def render(rows):
            return builder.render_reading_library(rows, [], [], [], BASE, "2026-12-25")
        body = render(entries)
        self.assertEqual(body,render([c,b,a]))
        self.assertIn('href="#editions"',body)
        block = body.split('<section id="editions"',1)[1].split('</section>')[0]
        self.assertIn('2027 年投行研报原题对照</h2>', block)
        self.assertNotIn('<p>', block)
        self.assertIn("美银 · 存储设备",block)
        self.assertIn("2027",block)
        self.assertIn("2026-12-03 收录",block)
        self.assertIn("30 页",block)
        self.assertIn("Outlook &amp; Assumptions",block)
        self.assertLess(block.index(c["id"]),block.index(a["id"]))
        self.assertLess(block.index(a["id"]),block.index(b["id"]))
        self.assertEqual(nodes(body)["CollectionPage"]["mainEntity"]["numberOfItems"],3)
        for item in entries:
            source = builder.render_report_seo_page(item, BASE, "2026-12-25")
            dest = re.search(r'href="\.\./(report\.html\?id=[^"]+available=1[^"]*)"',source)[1]
            self.assertIn('href="/'+dest+'"',block)
            self.assertIn('/reports/'+item["id"]+'.html',block)
        self.assertNotIn("request=membership",block)
        for edit in [
                dict(available=False), dict(pdf_archived=True), dict(page_count=0), dict(page_count=True),
                dict(date_folder="261299"), dict(date_folder="261231"), dict(date_folder="260305"),
                dict(title="BofA-Weather and harvesting"), dict(bank_name="另一个机构"),
                dict(title_zh="美银-其他主题：其他"), dict(title=a["title"]), dict(id=a["id"]),
                dict(title="Unverified-Storage Equipment"), dict(title="")]:
            self.assertNotIn('id="editions"',render([a,c,dict(b,**edit)]),edit)
        self.assertNotIn('id="editions"',render([dict(i,title=i["title"].replace("2027","20270")) for i in entries]))
        self.assertNotIn('href="#editions"',render([]))
        # The same dated publications should still be identifiable at New Year.
        january = builder.render_reading_library(entries, [], [], [], BASE, "2027-01-01")
        target = re.search(r'<article id="(edition-[0-9a-f]+)">', block)[1]
        self.assertIn('href="#'+target+'"', january)
        self.assertIn('id="'+target+'"', january)
        self.assertNotIn('id="editions"',builder.render_reading_library(
            entries, [], [], [], BASE, "2027-03-31"))
        self.assertEqual(builder.comparable_editions(entries, ""), (None, []))

    def test_only_single_ticker_company_titles_supply_a_missing_subject(self):
        src = "BMO-Example Energy Inc. (EXM.US) Quarterly results"
        label = quality.discovery_title("BMO：产量与订单变化", src, None, builder.INSTITUTION_HUBS, reading=True)
        self.assertEqual(label, "BMO研报解读：Example Energy（EXM.US）产量与订单变化")
        self.assertEqual(quality.discovery_title("AI：订单", "AI-Orders", None, builder.INSTITUTION_HUBS), "AI：订单")
        for original in ("Example (EXM.US) vs Another (ABC.US)", "Market outlook (EXM.US)",
                         "Example (2026)", "Example: customer change (EXM.US)"):
            self.assertEqual(quality.reading_subject("订单变化", original), "订单变化")
        self.assertEqual(quality.reading_subject("订单变化", "Example Co., Ltd.(002048) Update"),
                         "Example（002048）订单变化")

    def test_brand_names_are_derived_from_the_visible_public_identity(self):
        host = "https://library.example.org"
        aliases = quality.site_aliases(host, "AB文库")
        self.assertEqual(aliases, ["library", "AB 文库"])
        graph = nodes(builder.render_about_page(host, "2026-09-23"))
        self.assertEqual(graph["WebSite"]["alternateName"], graph["Organization"]["alternateName"])
        self.assertIn("library", graph["WebSite"]["alternateName"])


class InstitutionQualityTests(unittest.TestCase):
    def test_known_mistranslations_are_repaired_without_changing_other_banks_in_body(self):
        for wrong in ('花旗', '摩根大通'):
            fixed = quality.repair_institution_prefix('BofA-Global FX Weekly', wrong + '：外汇与花旗观点比较', builder.INSTITUTION_HUBS)
            self.assertEqual(fixed, '美银：外汇与花旗观点比较')
        self.assertEqual(quality.repair_institution_prefix('Comparison with BofA', '花旗：对比', builder.INSTITUTION_HUBS), '花旗：对比')

    def test_source_prefix_boundaries_and_multiword_aliases(self):
        for source in ('Microsystems', 'MSCI outlook', 'DBS outlook', 'GoldmanSachsville outlook'):
            self.assertEqual(quality.institution_prefix(source, builder.INSTITUTION_HUBS), (None, 0))
        definition, _ = quality.institution_prefix('Goldman Sachs: Micron', builder.INSTITUTION_HUBS)
        self.assertEqual(definition['slug'], 'goldman-sachs')

    def test_new_translation_protects_institution_and_numeric_identifiers(self):
        translator = mock.Mock()
        translator.translate.return_value = '__KC_PH_0002__-美光__KC_PH_0000__增长12.5%__KC_PH_0001__'
        actual = titles.translate_title('BofA-Micron(MU.US) growth 12.5%-260922', Namespace(_offline_translator=translator))
        self.assertEqual(actual, '美银-美光(MU.US)增长12.5%-260922')
        self.assertIn('12.5%', translator.translate.call_args.args[0])
        self.assertNotIn('BofA', translator.translate.call_args.args[0])

    def test_mutated_institution_placeholder_is_rejected(self):
        translator = mock.Mock()
        translator.translate.return_value = '花旗-错误译名'
        with self.assertRaisesRegex(RuntimeError, 'protected title identifier'):
            titles.translate_title('BofA-Outlook', Namespace(_offline_translator=translator))

    def test_placeholder_failure_retries_once_with_visible_boundaries(self):
        translator = mock.Mock()
        translator.translate.side_effect = [
            RuntimeError("Hy-MT2 changed, omitted, or duplicated a protected placeholder"),
            "__KC_PH_0001__-香港股票策略专家访谈要点 __KC_PH_0000__",
        ]
        result = titles.translate_title(
            'JPM-Hong Kong Equity Strategy Expert Call takeaways-260918',
            Namespace(_offline_translator=translator),
        )
        self.assertEqual(result, '摩根大通-香港股票策略专家访谈要点 -260918')
        self.assertEqual(translator.translate.call_count, 2)
        self.assertIn('takeaways __KC_PH_0000__', translator.translate.call_args.args[0])

    def test_retry_never_accepts_damaged_output_or_loops(self):
        translator = mock.Mock()
        translator.translate.return_value = '没有保留标识符'
        with self.assertRaisesRegex(RuntimeError, 'protected title identifier'):
            titles.translate_title('JPM-Outlook-260918', Namespace(_offline_translator=translator))
        self.assertEqual(translator.translate.call_count, 2)

    def test_quantity_failure_is_not_retried_as_a_placeholder_error(self):
        translator = mock.Mock()
        translator.translate.side_effect = RuntimeError('financial quantity mismatch')
        with self.assertRaisesRegex(RuntimeError, 'financial quantity mismatch'):
            titles.translate_title('JPM-Growth 12.5%-260918', Namespace(_offline_translator=translator))
        self.assertEqual(translator.translate.call_count, 1)

    def test_existing_catalog_repairs_without_model_request(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.json'
            path.write_text(json.dumps({'items': [report(title_zh='花旗：美光存储器研究')]}))
            with mock.patch.object(sys, 'argv', ['titles', '--catalog-path', str(path)]), mock.patch.object(titles, 'OfflineTranslator') as engine:
                self.assertEqual(titles.main(), 0)
            engine.assert_not_called()
            self.assertEqual(json.loads(path.read_text())['items'][0]['title_zh'], '美银：美光存储器研究')

    def test_dry_run_preserves_existing_catalog_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.json'
            path.write_text(json.dumps({'items': [report(title_zh='花旗：美光存储器研究')]}))
            before = path.read_bytes()
            with mock.patch.object(sys, 'argv', ['titles', '--catalog-path', str(path), '--dry-run']):
                titles.main()
            self.assertEqual(path.read_bytes(), before)

    def test_cache_and_public_rendering_cannot_restore_wrong_prefix(self):
        source = 'BofA-Global FX Weekly'
        entry = {'source': source, 'model': titles.MODEL_ID, 'prompt_version': titles.TITLE_PROMPT_VERSION, 'title_zh': '摩根大通：全球外汇周报'}
        key = titles.title_cache_key(source, titles.MODEL_ID)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'cache.json'
            path.write_text(json.dumps({'schema_version': 1, 'provider': titles.PROVIDER, 'entries': {key: entry}}))
            self.assertEqual(titles.load_title_cache(path)['entries'][key]['title_zh'], '美银：全球外汇周报')
        item = report(title=source, title_zh='花旗：全球外汇周报')
        self.assertEqual(builder.item_display_title(item), '美银：全球外汇周报')
        self.assertEqual(builder.public_catalog_item(item)['title_zh'], '美银:全球外汇周报')
        self.assertTrue(builder.report_browser_title(item).startswith('美银'))


class SourceMatchingTests(unittest.TestCase):
    def test_exact_name_links_punctuation_but_retains_report_date(self):
        idx = quality.ReportSourceIndex([report()])
        self.assertEqual(idx.resolve(article())[0], 'matched')
        self.assertEqual(idx.resolve(article(content='<p>Original report: BofA Micron MU.US Memory outlook 260921</p>'))[0], 'unmatched')

    def test_pipeline_counter_is_removed_only_before_known_bank(self):
        self.assertEqual(quality.document_name_key('09-BofA-Micron(MU.US)-260922.pdf'), quality.document_name_key('BofA Micron MU.US 260922'))
        self.assertNotEqual(quality.document_name_key('2026 forecast'), quality.document_name_key('forecast'))

    def test_duplicates_ambiguous_and_explicit_conflict_are_not_linked(self):
        idx = quality.ReportSourceIndex([report(), report('report-b')])
        self.assertEqual(idx.resolve(article())[0], 'ambiguous')
        other = report('other', title='UBS-Nvidia-260922', filename='UBS-Nvidia-260922.pdf')
        idx = quality.ReportSourceIndex([report(), other])
        self.assertEqual(idx.resolve(article(source_report_id='other'))[0], 'conflict')
        self.assertEqual(idx.resolve(article(source_report_id='report-a'))[0], 'matched')

    def test_multiple_sources_remain_ambiguous_and_fake_footer_script_ignored(self):
        idx = quality.ReportSourceIndex([report()])
        content = article()['content'] + '<p>Original report: UBS-Nvidia-260922</p>'
        self.assertEqual(idx.resolve(article(content=content))[0], 'ambiguous')
        content = '<script>Original report: BofA-Micron(MU.US)-Memory outlook-260922</script>'
        self.assertEqual(idx.resolve(article(content=content))[0], 'not_provided')

    def test_original_sidecar_wins_over_sanitized_footer_not_over_conflicting_id(self):
        row = article(source_report_name=report()['filename'], content='<p>Original report: BofA-经清洗的展示标题</p>')
        self.assertEqual(quality.ReportSourceIndex([report()]).resolve(row)[0], 'matched')
        row['source_report_id'] = 'unknown'
        self.assertEqual(quality.ReportSourceIndex([report()]).resolve(row)[0], 'unmatched')

    def test_source_metadata_never_exposes_directories_or_urls(self):
        self.assertEqual(quality.report_source_metadata({'source_pdf': '/private/batches/BofA-Micron.pdf'}), {'source_report_name': 'BofA-Micron.pdf'})
        for value in ('s3://private/token.pdf', 'https://example.com/a.pdf?token=secret', '../', '<script>.pdf'):
            self.assertEqual(quality.report_source_metadata({'source_pdf': value}), {})

    def test_schema_source_card_and_report_backlinks_share_canonical(self):
        row = builder.prepare_blog_discovery([article()], [report()])[0]
        rendered = builder.render_blog_article(row, BASE)
        schema = nodes(rendered)['BlogPosting']
        self.assertEqual(schema['citation']['url'], BASE + '/reports/report-a.html')
        self.assertNotIn('datePublished', schema['citation'])
        self.assertIn('目录收录日期：2026-09-22', rendered)
        self.assertIn('本篇依据的报告', rendered)
        back = builder.render_report_seo_page(report(), BASE, '2026-09-23', source_articles=[row])
        self.assertIn('/blog/' + row['slug'] + '.html', back)
        self.assertEqual(nodes(back)['Report']['abstract'], builder.report_citable_summary(report()))
        published = builder.prepare_blog_discovery([article()], [report(published_at='2026-09-21')])[0]
        card, schema = builder.render_blog_source_card(published, BASE)
        self.assertIn('原报告发布日期：2026-09-21', card)
        self.assertEqual(schema['datePublished'], '2026-09-21')

    def test_draft_sidecar_roundtrip_preserves_fingerprint_and_slug(self):
        with tempfile.TemporaryDirectory() as directory:
            drafts = Path(directory) / 'drafts'
            path = drafts / 'root' / '260922' / 'draft_payload_01.json'
            path.parent.mkdir(parents=True)
            raw = article()
            api_article = {key: raw[key] for key in ('title', 'content', 'digest', 'author')}
            payload = {'articles': [api_article], 'source_reports': [{'source_report_name': report()['filename']}]}
            path.write_text(json.dumps(payload))
            rows = builder.load_blog_draft_articles(drafts, date(2026, 7, 27))
            self.assertEqual(rows[0]['source_report_name'], report()['filename'])
            self.assertEqual(rows[0]['fingerprint'], builder.blog_article_fingerprint(api_article['title'], api_article['content']))
            archive = Path(directory) / 'archive'
            builder.persist_blog_archive(archive, rows, date(2026, 7, 27))
            loaded = builder.load_blog_archive(archive, date(2026, 7, 27))
            self.assertEqual(loaded[0]['slug'], rows[0]['slug'])
            self.assertEqual(loaded[0]['source_report_name'], report()['filename'])
            payload['source_reports'] = []
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, 'align'):
                builder.load_blog_draft_articles(drafts, date(2026, 7, 27))


class IntakeBindingTests(unittest.TestCase):
    prefix = '0001-12-' + report()['bank_name'] + '-'
    name = prefix + report()['filename'].split('-', 1)[1]

    def fresh(self, **kwargs):
        a = article(source_report_name=self.name, fingerprint='x' * 64)
        a.update(kwargs)
        return builder.merge_blog_articles([], [a])[0]

    def test_only_first_intake_can_opt_in_and_replay_does_not_reclassify_history(self):
        new = self.fresh()
        self.assertEqual(new['source_binding'], quality.ISSUE_BINDING)
        legacy = dict(new)
        del legacy['source_binding']
        snapshot = builder.blog_archive_record(legacy)
        replay = builder.merge_blog_articles([legacy], [new])[0]
        self.assertEqual(builder.blog_archive_record(replay), snapshot)
        self.assertNotIn('source_binding', replay)
        old = builder.prepare_blog_discovery([replay], [report()])[0]
        self.assertEqual(old['_source_status'], 'unmatched')
        self.assertNotIn('data-issue-binding', builder.render_blog_article(old, BASE))

    def test_public_intake_summary_separates_pending_and_historical(self):
        self.assertEqual(builder.source_intake_summary([]), {
            'policy': quality.ISSUE_BINDING, 'total': 0, 'links': {}})
        records = [*builder.prepare_blog_discovery([self.fresh()], [report()]),
                   *builder.prepare_blog_discovery([self.fresh()], []),
                   {'_source_status': 'matched'}, {'source_binding': 'old'}]
        self.assertEqual(builder.source_intake_summary(records), {
            'policy': quality.ISSUE_BINDING, 'total': 2, 'links': {'matched': 1, 'unmatched': 1}})

    def test_first_publication_shows_one_verified_source_before_existing_actions(self):
        fresh = self.fresh(date='2027-01-01', last_date='2027-01-01', slug='20270101-' + 'b' * 16)
        source = report('a' * 24, page_count=37)
        current = builder.prepare_blog_discovery([fresh], [source])[0]
        page = builder.render_blog_article(current, BASE)
        display = page.split('<article class="blog-article">', 1)[1].split('blog-article-content', 1)[0]
        self.assertLess(display.index('blog-source-card'), display.index('blog-next-step'))
        self.assertNotIn('把阅读变成自己的研究', display)
        self.assertNotIn('上方摘要和下文', display)
        self.assertIn('中文解读', display)
        self.assertIn('37 页', display)
        self.assertIn('2026-09-22 收录', display)
        self.assertEqual(display.count('data-auth-open="register" data-auth-placement="blog_article" data-guest-only'), 1)
        self.assertEqual(display.count('href="../research.html"'), 1)
        schema = nodes(page)['BlogPosting']
        citation = schema['citation']
        self.assertEqual(schema['isBasedOn']['@id'], citation['@id'])
        self.assertNotIn('datePublished', citation)
        card, = re.findall(r'<aside class="blog-source-card" data-issue-binding="1"[^>]*>(.*?)</aside>', display, re.S)
        self.assertEqual(re.findall(r'<a href="([^"]+)"', card), [citation['url']])
        self.assertIn(builder.html_escape(citation['name']), card)
        self.assertNotIn('href="../research.html"', card)
        self.assertNotIn('data-auth-open', card)
        dated = builder.prepare_blog_discovery([fresh], [dict(source, published_at="2026-09-21", page_count=None)])[0]
        card, citation = builder.render_blog_source_card(dated, BASE)
        self.assertIn('2026-09-21 发布', card)
        self.assertEqual(citation['datePublished'], '2026-09-21')
        self.assertNotIn('收录', card)
        self.assertNotIn('None', card)
        self.assertNotIn('页', card)

    def test_source_first_layout_preserves_archives_and_unverified_readings(self):
        fresh = self.fresh(date='2027-01-01', last_date='2027-01-01', slug='20270101-' + 'b' * 16)
        row = builder.prepare_blog_discovery([fresh], [report('a'*24)])[0]
        for other in (dict(row, date='2026-12-31', last_date='2027-01-02'), dict(row, source_binding=''),
                      dict(row, date='unknown'), dict(row, source_report_id='b'*24),
                      dict(row, _source_status='ambiguous'), dict(row, _source_status='unmatched'),
                      dict(row, bbg_script=True)):
            body = builder.render_blog_article(other, BASE)
            self.assertNotIn('blog-reading-links', body)
            self.assertIn('把阅读变成自己的研究', body)
        absent = builder.prepare_blog_discovery([fresh], [])[0]
        page = builder.render_blog_article(absent, BASE)
        self.assertNotIn('citation', nodes(page)['BlogPosting'])
        self.assertIn('来源核对', page)
        self.assertNotIn('blog-reading-links', page)

    def test_guest_option_is_prospective_and_preserves_the_exact_target(self):
        def render(**kw):
            return builder.render_report_seo_page(report("a" * 24, **kw), BASE, '2027-01-04')
        marker = ' data-detail-entry="1"'
        since = '2026-12-30 00:02:00 +0800'
        old = render()
        new = render(first_seen_at_bjt=since)
        self.assertEqual(new.count(marker), 1)
        self.assertEqual(nodes(new)['WebPage']['dateModified'], since[:10])
        self.assertEqual(nodes(new)['Report'], nodes(old)['Report'])
        self.assertNotIn('datePublished', nodes(new)['Report'])
        search = re.search(r'<a class="secondary-button" href="\.\./\?q=[^"]+" rel="nofollow">', new)
        self.assertIsNotNone(search)
        self.assertEqual(new.split('<body')[1].replace(marker, '').replace(
            search[0], search[0].replace(' rel="nofollow"', '')), old.split('<body')[1])
        for changed in [dict(available=False), dict(pdf_archived=True), dict(available='0')]:
            self.assertNotIn(marker, render(first_seen_at_bjt=since, **changed))
        for stamp in ['', '2026-12-29 23:59:59 +0800', '2026-12-30 27:10:00 +0800',
                      '2026-12-30', '2027-01-06 00:10:11 +0800', '2027-02-31 00:10:11 +0800']:
            self.assertEqual(old, render(first_seen_at_bjt=stamp))

    def test_first_listing_orders_recent_surfaces_and_describes_only_the_public_page(self):
        from email.utils import parsedate_to_datetime
        seen = '2026-12-30 00:03:01 +0800'
        rid = 'a' * 24
        row = report(rid, first_seen_at_bjt=seen, published_at='2026-09-22')
        stale = [report(f'prior-{i}', server_modified='2026-12-29T12:00:00Z') for i in range(105)]
        withheld = report('b' * 24, first_seen_at_bjt=seen, bank_code='JEF')
        catalog = {'updated_at_bjt': '2027-01-10 01:00:00 +0800', 'items': [*stale, row, withheld]}
        target = BASE + '/reports/' + rid + '.html'
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            source = (ROOT / 'portal_suite/site_src/index.html').read_text()
            (root / 'index.html').write_text(source)
            builder.build_seo_outputs(root, catalog, BASE)
            homepage = (root / 'index.html').read_text()
            self.assertIn('id="searchInput"', homepage)
            self.assertIn('WebSite', nodes(homepage))
            self.assertNotIn('search_term_string', homepage)
            self.assertIn('href="' + target + '"', homepage)
            self.assertNotIn(withheld['id'], homepage)
            details = nodes((root / 'reports' / (rid + '.html')).read_text())
            self.assertEqual(details['Report']['datePublished'], '2026-09-22')
            self.assertEqual(details['Report']['dateModified'], builder.report_page_lastmod(row))
            self.assertEqual(details['WebPage']['dateModified'], seen[:10])
            for name in ('reports-1', 'baidu', 'sogou'):
                records = ET.parse(root / f'sitemap-{name}.xml').getroot()
                matches = [e.findtext('{*}lastmod') for e in records if e.findtext('{*}loc') == target]
                self.assertEqual(matches, [seen[:10]])
            feed = ET.parse(root / 'feed.xml')
            self.assertEqual(parsedate_to_datetime(feed.findtext('./channel/lastBuildDate')).strftime(
                '%Y-%m-%d %H:%M:%S %z'), catalog['updated_at_bjt'])
            newest = feed.find('./channel/item')
            self.assertEqual(newest.findtext('link'), target)
            self.assertEqual(newest.findtext('guid'), target)
            self.assertEqual(parsedate_to_datetime(newest.findtext('pubDate')).strftime('%Y-%m-%d %H:%M:%S %z'), seen)
            self.assertNotIn(withheld['id'], (root / 'feed.xml').read_text())
            self.assertNotIn('?', newest.findtext('link'))
            self.assertEqual(builder.listing_lastmod(row, '2028-01-10'), seen[:10])

    def test_only_new_verified_visible_backlinks_can_advance_the_listing_date(self):
        rid = 'c' * 24
        row = report(rid)
        source = {**self.fresh(), 'date': '2027-01-02', 'last_date': '2027-01-02'}
        linked = builder.prepare_blog_discovery([source], [row])[0]
        page = builder.render_report_seo_page(row, BASE, '2027-01-03', source_articles=[linked])
        self.assertEqual(nodes(page)['WebPage']['dateModified'], '2027-01-02')
        prior = builder.report_page_lastmod(row)
        self.assertEqual(nodes(page)['Report']['dateModified'], prior)
        for change in ({'source_binding': ''}, {'_source_status': 'unmatched'}, {'source_report_id': 'another'},
                       {'last_date': '2027-08-09'}):
            self.assertEqual(builder.listing_lastmod(row, '2027-01-03', [{**linked, **change}]), prior)
        self.assertEqual(builder.listing_lastmod(row, '2027-01-03', [{}] * 6 + [linked]), prior)

    def test_other_website_actions_and_existing_search_links_are_preserved(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            action = {'@type': 'SearchAction', 'target': BASE + '/other?query={term}'}
            entity = {'@type': 'WebSite', 'url': BASE, 'potentialAction': action}
            query = '<a href="/?q=sample">test</a>'
            (root / 'index.html').write_text('<script type="application/ld+json">' + json.dumps(entity)
                                             + '</script><main>' + query + '</main>')
            builder.enhance_public_landing_pages(root, BASE)
            page = (root / 'index.html').read_text()
            self.assertIn(query, page)
            self.assertEqual(nodes(page)['WebSite']['potentialAction'], action)

    def test_forward_and_reverse_links_use_the_same_public_record(self):
        rid = 'a' * 24
        issue = report(rid)
        source = self.fresh()
        rows = builder.prepare_blog_discovery([source], [issue])
        self.assertEqual(rows[0]['source_report_id'], rid)
        link = BASE + '/reports/' + rid + '.html'
        article_html = builder.render_blog_article(rows[0], BASE)
        node = nodes(article_html)['BlogPosting']
        self.assertEqual(node['citation']['url'], link)
        self.assertEqual(node['isBasedOn']['@id'], link + '#report')
        self.assertIn('data-issue-binding="1"', article_html)
        self.assertIn('href="' + link + '"', article_html)
        again = builder.prepare_blog_discovery(rows, [issue])
        reverse = builder.render_report_seo_page(issue, BASE, '2026-09-23', source_articles=again)
        self.assertEqual(nodes(reverse)['Report']['subjectOf'][0]['url'], node['url'])
        self.assertIn('href="' + node['url'] + '"', reverse)
        self.assertNotIn('source_report_id', source)
        self.assertNotIn(self.prefix, article_html)

    def test_archived_alias_preserves_the_only_available_verified_issue(self):
        active = report()
        old = report('older', available=False, pdf_archived=True)
        for key in ('title', 'filename'):
            old[key] = old[key].replace('BofA-', 'BofA Securities-')
        incoming = self.fresh(source_report_name=self.name.replace(active['bank_name'], 'BofA Securities'))
        for group in ([active, old], [old, active]):
            row, = builder.prepare_blog_discovery([incoming], group)
            self.assertEqual((row['_source_status'], row['source_report_id']), ('matched', active['id']))
            self.assertEqual(nodes(builder.render_blog_article(row, BASE))['BlogPosting']['citation']['url'],
                             BASE + '/reports/' + active['id'] + '.html')
        for changes in [dict(pdf_archived=False), dict(available=True), dict(available=None),
                        dict(bank_code='OTHER'), dict(bank_code=''), dict(title=old['title']+' extra'),
                        dict(filename=old['filename'].replace('260922', '260926')), dict(institution='JEF')]:
            row, = builder.prepare_blog_discovery([incoming],[active, dict(old, **changes)])
            self.assertEqual(row['_source_status'], 'ambiguous', changes)
        for banned in [active['id'],old['id']]:
            row, = builder.prepare_blog_discovery([incoming], [active, old], retired_ids={banned})
            self.assertEqual(row['_source_status'], 'ambiguous')
        row, = builder.prepare_blog_discovery([incoming], [active, old, report('another')])
        self.assertEqual(row['_source_status'], 'ambiguous')

    def test_delayed_and_withdrawn_sources_do_not_expose_restricted_records(self):
        entry = self.fresh()
        pending = builder.prepare_blog_discovery([entry], [])[0]
        self.assertNotIn('citation', nodes(builder.render_blog_article(pending, BASE))['BlogPosting'])
        self.assertEqual(builder.prepare_blog_discovery([entry], [report()])[0]['_source_status'], 'matched')
        blocked = set()
        self.assertEqual(builder.prepare_blog_discovery([entry], [report()], blocked, {'report-a'}), [])
        self.assertIn(entry['slug'], blocked)
        self.assertEqual(builder.prepare_blog_discovery([entry], [report(bank_code='JEF')]), [])

    def test_require_unique_issuer_complete_issue_date_and_every_number(self):
        index = quality.ReportSourceIndex([report()], builder.INSTITUTION_HUBS)
        self.assertEqual(index.resolve(self.fresh())[0], 'matched')
        self.assertEqual(index.resolve(self.fresh(source_report_name=self.name[5:]))[0], 'matched')
        imprint = self.name.replace(report()['bank_name'], 'BofA Securities')
        self.assertEqual(index.resolve(self.fresh(source_report_name=imprint))[0], 'matched')
        for wrong in (imprint.replace('Securities', 'Research'), imprint.replace('260922', '260923'),
                      imprint.replace('Memory', 'Memory 2')):
            self.assertEqual(index.resolve(self.fresh(source_report_name=wrong))[0], 'unmatched')
        for a, b in [('260922','260923'), ('260922','260932'), ('260922',''), ('Memory', 'Memory 2'),
                     (report()['bank_name'], 'MS'), ('0001-', '2026-'), ('MU.US', 'MU.UK')]:
            self.assertEqual(index.resolve(self.fresh(source_report_name=self.name.replace(a,b)))[0], 'unmatched')
        for extra in (report('report-b'), report('report-a', page_count=25)):
            other = quality.ReportSourceIndex([report(), extra], builder.INSTITUTION_HUBS)
            self.assertEqual(other.resolve(self.fresh())[0], 'ambiguous')
        wrong = quality.ReportSourceIndex([report(), report('other', title='B', filename='B.pdf')],
                                          builder.INSTITUTION_HUBS)
        self.assertEqual(wrong.resolve(self.fresh(source_report_id='other'))[0], 'conflict')

    def test_literal_title_match_requires_the_confirmed_wrapper(self):
        title = 'Publisher (T.US) Update 22.5%-260922'
        item = report('public', title=title, filename=title+'.pdf')
        index = quality.ReportSourceIndex([item], builder.INSTITUTION_HUBS)
        name = '0003-04-Publisher -T.US- Update 22.5%-260922.pdf'
        self.assertEqual(index.resolve(self.fresh(source_report_name=name))[0], 'matched')
        for changed in (name[5:], name.replace('22.5%', '22.5'), name.replace('22.5%', '22-5%')):
            self.assertEqual(index.resolve(self.fresh(source_report_name=changed))[0], 'unmatched')
        self.assertEqual(index.resolve(article(content='<p>Original report: ' + name + '</p>'))[0], 'unmatched')

    def test_marker_survives_archive_without_changing_slug_or_content(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            draft = root / 'drafts' / 'root' / '260922' / 'draft_payload_01.json'
            draft.parent.mkdir(parents=True)
            raw = {k:article()[k] for k in ('title', 'content', 'digest', 'author')}
            draft.write_text(json.dumps(dict(articles=[raw],source_reports=[{'source_report_name':self.name}])))
            since = date(2026, 7, 27)
            entries = builder.load_blog_draft_articles(root/'drafts', since)
            queued = builder.merge_blog_articles([], entries)
            builder.persist_blog_archive(root/'archive', queued, since)
            archived, = builder.load_blog_archive(root/'archive', since)
            for key in ('fingerprint','slug','content','source_report_name'):
                self.assertEqual(entries[0][key], archived[key])
            self.assertEqual(archived['source_binding'], quality.ISSUE_BINDING)


class RecentEntryTests(unittest.TestCase):
    day = "2027-01-02"

    def setUp(self):
        self.doc = report("a"*24, title="BofA-Micron (MU.US) DRAM growth +10%-261231",
                          first_seen_at_bjt="2026-12-31 08:10:00 +0800", date_folder="261231")
        self.doc["filename"] = self.doc["title"] + ".pdf"
        self.text = dict(self.doc, id="b"*24, available=False, pdf_archived=True, page_count=None,
                         title_zh="", first_seen_at_bjt=self.day+" 07:00:00 +0800")
        for key in ("title", "filename"):
            self.text[key] = self.doc[key].replace("BofA-", "BofA Securities-")

    def test_one_original_in_new_lists_without_rewriting_the_archive(self):
        items = [self.text, self.doc]
        original = deepcopy(items)
        pages = [builder.render_home_discovery(items, [], BASE, self.day),
                 builder.render_reading_library(items, [], [], [], BASE, self.day, comparisons=("2027", [])),
                 builder.render_report_feed({"items": items}, BASE, self.day)]
        for page in pages:
            self.assertIn("/reports/"+self.doc["id"]+".html", page)
            self.assertNotIn("/reports/"+self.text["id"]+".html", page)
        self.assertEqual(items, original)
        self.assertIn("/reports/"+self.text["id"]+".html",
                      builder.render_report_seo_page(self.text, BASE, self.day))
        row = ET.fromstring(pages[-1]).find("channel/item")
        self.assertEqual(row.findtext("guid"), row.findtext("link"))
        self.assertIn("31 Dec 2026", row.findtext("pubDate"))

    def test_only_one_exact_and_available_counterpart_can_replace_a_listing(self):
        for patch in [dict(available=False), dict(pdf_archived=True), dict(bank_code="JEF"),
                      dict(bank_code="GS"), dict(first_seen_at_bjt=""), dict(first_seen_at_bjt="2027-01-03 07:00:00 +0800"),
                      dict(filename="another.pdf"), dict(published_at="2026-12-30")]:
            with self.subTest(keys=list(patch)):
                self.assertEqual(builder.recent_index_copies([self.text, dict(self.doc, **patch)], self.day), set())
        for term, replacement in [("+10%", "-10%"), ("+10%", "+11%"), ("261231", "261230"), ("MU.US", "MU.TW")]:
            changed = dict(self.doc)
            for key in ("title","filename"):
                changed[key] = changed[key].replace(term, replacement)
            self.assertEqual(builder.recent_index_copies([self.text, changed], self.day), set())
        for rows in [[self.text], [self.text, self.doc, dict(self.doc, id="c"*24)],
                     [self.doc, dict(self.text, first_seen_at_bjt="2026-12-28 13:00:00 +0800")]]:
            self.assertEqual(builder.recent_index_copies(rows, self.day), set())

    def test_follow_up_items_fill_newly_available_space(self):
        other = report("d"*24, title="Another issue", filename="Another issue.pdf")
        self.assertEqual(builder.featured_reports([self.text, self.doc, other], self.day, 2), [self.doc, other])
        self.assertEqual(builder.featured_reports([self.text, self.doc, other], self.day, 2, {self.doc["id"]}), [other])
        self.assertEqual(builder.featured_reports([self.text, other], self.day, 2), [self.text, other])


class DisplayQualityTests(unittest.TestCase):
    def test_market_term_in_display_title_keeps_catalog_and_links_stable(self):
        row = report(id='c' * 24, title='Chinese National Team and A-share ETF flows',
                     title_zh='中国国足与ETF资金流', first_seen_at_bjt='2026-09-23 08:00:00 +0800')
        before = deepcopy(row)
        self.assertEqual(builder.item_display_title(row), '中国国家队与ETF资金流')
        self.assertEqual(builder.item_display_title(dict(row, title='China’s national team and equity market flows')),
                         '中国国家队与ETF资金流')
        self.assertEqual(builder.catalog_display_title(row), row['title_zh'])
        page = builder.render_report_seo_page(row, BASE, '2027-01-02')
        self.assertIn('中国国家队', nodes(page)['Report']['headline'])
        self.assertIn('中国国家队', nodes(page)['WebPage']['name'])
        self.assertNotIn('国足', page)
        self.assertIn('report.html?id=' + row['id'], page)
        self.assertEqual(row, before)
        for name in ('Chinese National Team sponsorships', 'National team and ETFs',
                     'Chinese national team: soccer sponsorship and equity markets',
                     'Chinese national team in the equity market for sportswear'):
            self.assertEqual(builder.item_display_title(dict(row, title=name)), row['title_zh'])

    def test_sentence_excerpt_keeps_decimals_and_never_manufactures_a_period(self):
        value = 'Earnings were 4.10 dollars. The next sentence is much too long for this budget.'
        self.assertEqual(quality.sentence_excerpt(value, 30), 'Earnings were 4.10 dollars.')
        self.assertEqual(quality.sentence_excerpt('未结束的长句' * 30, 50), '')
        self.assertEqual(quality.sentence_excerpt('短摘要', 50), '短摘要')

    def test_known_fedex_repair_is_guarded_and_archive_is_unchanged(self):
        override = builder.discovery_editorial_overrides()['20260922-3526286512146198']
        raw = article(slug='20260922-3526286512146198', title=override['expected_title'],
                      content='<p>' + override['expected_title'] + '</p><p>FedEx Freight（FDXF）盈利预测按日历年整理。</p>')
        before = deepcopy(raw)
        fixed = builder.prepare_blog_discovery([raw], [])[0]
        self.assertEqual(raw, before)
        self.assertEqual(fixed['title'], builder.public_brand_text(override['title']))
        self.assertNotIn(override['expected_title'], fixed['content'])
        self.assertEqual(fixed['slug'], raw['slug'])
        no_match = article(slug=raw['slug'], title=raw['title'], content='<p>无对应来源内容。</p>')
        self.assertEqual(builder.prepare_blog_discovery([no_match], [])[0]['title'], raw['title'])

    def test_historic_digest_drops_duplicate_banner_and_partial_final_sentence(self):
        title = '美光行业观察'
        digest = '外资精译 ' + title + ' ' + '这是有完整口径的研究句子。' * 12 + '这是被截断的下一句'
        fixed = builder.prepare_blog_discovery([article(title=title, digest=digest)], [])[0]['digest']
        self.assertNotIn(title, fixed)
        self.assertNotIn('被截断', fixed)
        self.assertTrue(fixed.endswith('。'))

    def test_ticker_and_fine_topic_relevance_reaches_beyond_latest_40(self):
        seed = report('seed', date_folder='260601', server_modified='2026-06-01T00:00:00Z')
        older = report('older', title='UBS-Micron(MU.US)-DRAM research', bank_code='UBS', bank_name='UBS', date_folder='260602', server_modified='2026-06-02T00:00:00Z')
        unrelated = [report(f'other-{i}', title=f'BofA-Microsoft cloud {i}', filename=f'BofA-Microsoft cloud {i}.pdf', title_zh=f'微软云研究{i}') for i in range(70)]
        result = builder.build_related_reports([seed, older, *unrelated])
        self.assertEqual(result['seed'][0]['id'], 'older')
        self.assertNotIn('seed', [row['id'] for row in result['seed']])
        self.assertEqual(result, builder.build_related_reports([seed, older, *unrelated]))

    def test_short_ticker_does_not_match_unrelated_word(self):
        self.assertNotIn('micron', quality.research_entities('museum music MU volume')[0])
        self.assertIn('micron', quality.research_entities('Company (MU.US)')[0])

    def test_topic_hub_does_not_use_incidental_full_body(self):
        definition = next(row for row in builder.TOPIC_HUBS if row['slug'] == 'tech-ai-semis')
        incidental = article(title='欧洲通胀走势', digest='消费者价格口径变化。', content='<p>Artificial intelligence data centers semiconductors.</p>')
        focused = article(title='HBM存储器与半导体行业', digest='AI需求口径。')
        rows = builder.topic_hub_related_articles(definition, [incidental, focused])
        self.assertEqual(rows, [focused])

    def test_home_has_crawlable_reports_and_articles_without_javascript(self):
        html = builder.render_home_discovery([report(f'r-{i}') for i in range(30)], [article(slug=f'article-{i}') for i in range(10)], BASE)
        self.assertEqual(len(re.findall(r'href="[^" ]*/reports/r-\d+\.html"', html)), 24)
        self.assertEqual(len(re.findall(r'href="[^" ]*/blog/article-\d+\.html"', html)), 6)
        self.assertNotIn('<script', html)
        source = (ROOT / 'portal_suite/site_src/index.html').read_text()
        self.assertIn('PUBLIC_DISCOVERY_START', source)
        self.assertIn('id="searchInput"', source)

    def test_hub_pagination_canonical_sitemap_and_stable_entities(self):
        items = [report(f'r-{i}') for i in range(205)]
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            builder.build_seo_outputs(out, {'items': items, 'updated_at_bjt': '2026-09-23 12:00:00'}, blog_articles=[])
            urls = {row.text for row in ET.parse(out / 'sitemap-pages.xml').getroot().findall('.//{*}loc')}
            for root, entity in [('reports/institutions/bank-of-america/', 'organization'), ('reports/topics/tech-ai-semis/', 'topic')]:
                for page, count in [(1, 100), (2, 100), (3, 5)]:
                    filename = 'index.html' if page == 1 else f'page-{page}.html'
                    canonical = BASE + '/' + root + ('' if page == 1 else filename)
                    self.assertIn(canonical, urls)
                    html = (out / root / filename).read_text()
                    schema = nodes(html)
                    self.assertEqual(schema['CollectionPage']['url'], canonical)
                    self.assertEqual(schema['ItemList']['numberOfItems'], count)
                    self.assertEqual(schema['CollectionPage']['about']['@id'], BASE + '/' + root + '#' + entity)
                    self.assertIn(f'rel="canonical" href="{canonical}"', html)
                    if page == 2:
                        self.assertIn('href="./"', html)
                        self.assertIn('href="page-3.html"', html)
                        self.assertIn('第 2 页', html)
            self.assertFalse((out / 'reports/institutions/ubs').exists())


class PublishedCrawlerPolicyTests(unittest.TestCase):
    def test_specific_search_groups_longest_rule_and_training_separation(self):
        text = 'User-agent: *\nDisallow: /\nUser-agent: OAI-SearchBot\nAllow: /\nDisallow: /api/\nUser-agent: GPTBot\nDisallow: /\n'
        self.assertTrue(audit.robots_path_allowed(text, 'OAI-SearchBot', '/reports/a.html'))
        self.assertFalse(audit.robots_path_allowed(text, 'OAI-SearchBot', '/api/private'))
        self.assertFalse(audit.robots_path_allowed(text, 'GPTBot', '/'))
        self.assertTrue(audit.robots_path_allowed('User-agent: *\nDisallow: /reports/*\nAllow: /reports/public$\n', 'Bingbot', '/reports/public'))
        self.assertFalse(audit.robots_path_allowed('User-agent: *\nDisallow: /reports/*\nAllow: /reports/public$\n', 'Bingbot', '/reports/public-other'))

    def test_grouped_agents_and_duplicate_group_merge(self):
        text = 'User-agent: OAI-SearchBot\nUser-agent: PerplexityBot\nDisallow: /reports/\nUser-agent: OAI-SearchBot\nAllow: /reports/open\n'
        self.assertFalse(audit.robots_path_allowed(text, 'PerplexityBot', '/reports/a'))
        self.assertTrue(audit.robots_path_allowed(text, 'OAI-SearchBot', '/reports/open'))

    def test_challenge_detection_and_readonly_audit_failure(self):
        import test_audit_portal_seo_live as fixtures
        routes = fixtures.healthy_routes()
        routes[BASE + '/robots.txt'] = fixtures.result(200, BASE + '/robots.txt', 'User-agent: *\nAllow: /\nSitemap: '+BASE+'/sitemap.xml\nUser-agent: OAI-SearchBot\nDisallow: /\n')
        response = fixtures.result(200, BASE + '/reports/report-a.html', '<title>Just a moment...</title>')
        self.assertTrue(audit.is_challenge_response(response))
        routes[response.final_url] = response
        result = audit.audit_site(BASE, indexnow_key=fixtures.KEY, sample_size=18, fetcher=fixtures.FakeFetcher(routes))
        serialized = json.dumps(result)
        self.assertIn('search_agent_blocked', serialized)
        self.assertIn('challenge_response', serialized)

    def test_new_contract_runs_in_production_validation_and_pr_checks(self):
        for filename in ('public-identity-guard.yml', 'neutral-edge-cutover.yml'):
            text = (ROOT / '.github/workflows' / filename).read_text()
            self.assertIn('scripts/test_portal_discovery_quality.py', text)
            if filename == 'neutral-edge-cutover.yml':
                self.assertIn('--build-contract scripts/portal_discovery_quality.py', text)
                self.assertIn('--build-contract portal_suite/discovery_editorial.json', text)


class PaginatedTopicIdentityTests(unittest.TestCase):
    def test_topic_page_titles_and_entity_urls_are_stable(self):
        definition = builder.TOPIC_HUBS[2]
        items = [report(f"topic-{index}") for index in range(201)]
        pages = [builder.render_topic_hub(definition, items, [], BASE, "2026-09-23", page_number=n)
                 for n in (1, 2, 3)]
        titles = [re.search(r"<title>(.*?)</title>", page).group(1) for page in pages]
        self.assertEqual(len(set(titles)), 3)
        self.assertIn("第 2 页", titles[1])
        root = BASE + "/" + builder.topic_hub_path(definition)
        for page in pages:
            entity = nodes(page)["CollectionPage"]["about"]
            self.assertEqual(entity["@id"], root + "#topic")
            self.assertEqual(entity["url"], root)


if __name__ == '__main__':
    unittest.main()
