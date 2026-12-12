#!/usr/bin/env python3
"""Exercise actual partial-source PDF generation with no model or publication."""
import hashlib
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch

import fitz
import publish_daily_market_views as publisher
from market_views_publication import validate_daily_delivery_pdf


class DailyDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        originals = self.root / 'originals'
        originals.mkdir()
        rows = []
        for index in range(4):
            name = f'{index:02d}-Market-research.pdf'
            path = originals / name
            with fitz.open() as document:
                page = document.new_page()
                page.insert_textbox(fitz.Rect(40, 40, 550, 700),
                    f'Research institution {index}\nMarket outlook and industrial demand\n\n'
                    'Market demand remains supported by a gradual recovery in household income and investment. '
                    'Interest rates are expected to remain stable while inflation moderates over the next quarter. '
                    'Industrial earnings increased by 12 percent as export orders and operating margins improved. '
                    'The report expects energy demand to grow moderately alongside the recovery in global production.', fontsize=12)
                document.save(path)
            rows.append({'process_local_path': f'_selected_macro_pdfs/{name}',
                         'content_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        manifest = self.root / 'selected_to_process_manifest.json'
        manifest.write_text(json.dumps(rows))
        self.context = {'date_folder': '261014', 'source_run_id': '123456',
            'source_execution_sha': 'a' * 40, 'manifest_path': str(manifest),
            'selected_manifest_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest(),
            'originals_dir': str(originals), 'handoff_dir': str(self.root / 'handoff'),
            'available_dir': str(self.root / 'available'), 'reports_per_shard': 0,
            'unavailable_originals': []}

    def tearDown(self):
        self.temp.cleanup()

    def assert_reader_editions(self, workspace, result, *omission_markers):
        public = Path(result['public_pdf'])
        private = workspace / 'rendered' / self.context['date_folder'] / public.name
        for path in (private, public):
            with self.subTest(edition=path.parent.name), fitz.open(path) as pdf:
                self.assertGreater(len(pdf), 1)
                body = ''.join(page.get_text() for page in pdf)
                labels = ''.join(item[1] for item in pdf.get_toc())
                visible = ''.join((body + labels + (pdf.metadata.get('title') or '') +
                                   (pdf.metadata.get('subject') or '')).split())
                self.assertIn('本期研究来源', body)
                self.assertIn('Marketdemand', visible)
                sources = body.rsplit('本期研究来源', 1)[-1].split('Disclaimer', 1)[0]
                citations = re.findall(r'\[(\d+)\]\s*([^\n]+)', sources)
                self.assertEqual([int(number) for number, title in citations if title.strip()],
                                 list(range(1, result['included_reports'] + 1)))
                self.assertNotRegex(visible, r'R\d{3,}')
                for marker in ('跳过文件', '暂未纳入', '未完成来源', '已整理', '已尝试', '暂缺',
                               '覆盖概览', '交付时限', 'OCR', '.pdf', *omission_markers):
                    self.assertNotIn(marker, visible)

    def test_missing_source_and_disabled_model_preserve_counts_only_in_receipt(self):
        with patch('upload_market_view_to_r2.upload_market_view') as upload, \
             patch.dict('os.environ', {'DEEPSEEK_API_KEY': ''}):
            result = publisher.deliver(self.context, self.root / 'run',
                acceptance_only=True, force_fallback=True)
        upload.assert_not_called()
        self.assertEqual((3, 4, 1), tuple(result[key] for key in ('included_reports', 'expected_reports', 'skipped_reports')))
        self.assertEqual(0, result['production_writes'])
        self.assertEqual(0, result['model_calls'])
        self.assertTrue(Path(result['public_pdf']).is_file())
        output = self.root / 'run' / 'rendered' / '261014'
        stats = json.loads((output / 'market_views_render_stats.json').read_text())
        self.assertLessEqual(stats['page_count'], 70)
        self.assertLessEqual(stats['module_count'], 10)
        self.assertEqual(result['pdf_sha256'], stats['pdf_sha256'])
        summary = json.loads((output / 'market_views_structured.json').read_text())
        self.assertEqual('daily-digest', summary['source_kind'])
        self.assertEqual(3, summary['delivery_coverage']['included_reports'])
        self.assertEqual('acceptance_injected_missing', summary['skipped_reports'][0]['reason'])
        self.assert_reader_editions(self.root / 'run', result, '3/4', '00-Market-research',
                                    'acceptance_injected_missing')
        receipt = json.loads((self.root / 'run/sources/261014/daily_delivery_receipt.json').read_text())
        summary['skipped_reports'][0]['reason'] = 'different_reason'
        (output / 'market_views_structured.json').write_text(json.dumps(summary))
        with self.assertRaisesRegex(ValueError, 'daily_delivery_pdf_omissions_missing'):
            validate_daily_delivery_pdf(output / Path(result['public_pdf']).name, receipt)

    def test_manifest_mutation_refuses_source_rebinding(self):
        manifest = Path(self.context['manifest_path'])
        manifest.write_text(manifest.read_text() + '\n')
        with self.assertRaisesRegex(ValueError, 'manifest_changed'):
            publisher.assemble(self.context, self.root / 'run')

    def test_brand_normalization_preserves_exact_omitted_source_identity(self):
        manifest = Path(self.context['manifest_path'])
        rows = json.loads(manifest.read_text())
        omitted_name = '00-Nomura-Morgan Stanley-市场研究.pdf'
        rows[0]['process_local_path'] = '_selected_macro_pdfs/' + omitted_name
        manifest.write_text(json.dumps(rows, ensure_ascii=False))
        self.context.update(
            selected_manifest_sha256=hashlib.sha256(manifest.read_bytes()).hexdigest(),
            unavailable_originals=[{'source_pdf': 'Goldman Sachs-未下载.pdf',
                                    'reason': 'original_download_failed'}])
        result = publisher.deliver(self.context, self.root / 'branded', acceptance_only=True)
        output = self.root / 'branded' / 'rendered' / self.context['date_folder']
        receipt = json.loads((self.root / 'branded/sources' / self.context['date_folder'] /
                              'daily_delivery_receipt.json').read_text())
        summary = validate_daily_delivery_pdf(output / Path(result['public_pdf']).name, receipt)
        self.assertEqual(summary['skipped_reports'][0]['source_pdf'], omitted_name)
        self.assertEqual(summary['unavailable_originals'], self.context['unavailable_originals'])
        self.assertEqual((3, 5, 1), tuple(result[key] for key in
                         ('included_reports', 'expected_source_reports', 'skipped_reports')))
        self.assert_reader_editions(self.root / 'branded', result, '3/5', '3/4', 'NOM-MS',
                                    'Nomura', 'GoldmanSachs', '未下载', 'original_download_failed')

    def test_valid_but_short_source_is_omitted_before_receipt_and_healthy_pdf_renders(self):
        originals = self.root / 'two-originals'
        originals.mkdir()
        rows = []
        texts = [
            ('00-short.pdf', 'Market demand is improving as policy support helps revenue growth.'),
            ('01-healthy.pdf', 'Market demand is improving as policy support helps revenue growth. '
             'Revenue growth is expected to remain strong because consumer demand continues to increase across the economy.'),
        ]
        for name, text in texts:
            path = originals / name
            with fitz.open() as document:
                page = document.new_page()
                page.insert_textbox(fitz.Rect(40, 40, 540, 300), text, fontsize=11)
                document.save(path)
            rows.append({'process_local_path': f'_selected_macro_pdfs/{name}',
                         'content_sha256': hashlib.sha256(path.read_bytes()).hexdigest()})
        manifest = self.root / 'two-selected.json'
        manifest.write_text(json.dumps(rows))
        context = {**self.context, 'manifest_path': str(manifest), 'originals_dir': str(originals),
                   'selected_manifest_sha256': hashlib.sha256(manifest.read_bytes()).hexdigest()}
        with patch('upload_market_view_to_r2.upload_market_view') as upload, \
             patch.dict('os.environ', {'DEEPSEEK_API_KEY': ''}):
            result = publisher.deliver(context, self.root / 'two-run', acceptance_only=True)
        upload.assert_not_called()
        self.assertEqual((1, 2, 1), tuple(result[key] for key in ('included_reports', 'expected_reports', 'skipped_reports')))
        receipt = json.loads((self.root / 'two-run/sources/261014/daily_delivery_receipt.json').read_text())
        self.assertEqual(('skipped', 'source_content_too_short'),
                         (receipt['reports'][0]['status'], receipt['reports'][0]['reason']))
        self.assertEqual('included', receipt['reports'][1]['status'])
        self.assert_reader_editions(self.root / 'two-run', result, '1/2', '00-short',
                                    'source_content_too_short')

    def test_acceptance_fault_cannot_be_selected_for_production(self):
        with self.assertRaisesRegex(ValueError, 'acceptance_only'):
            publisher.deliver(self.context, self.root / 'run', force_fallback=True)

    def test_acceptance_rejects_a_rendered_issue_with_missing_omission_inventory(self):
        def corrupt_summary(arguments, timeout):
            publisher.run_command(arguments, timeout)
            if arguments[0] == 'scripts/build_market_views_pdf.py':
                path = self.root / 'invalid/rendered/261014/market_views_structured.json'
                summary = json.loads(path.read_text())
                summary['skipped_reports'] = []
                path.write_text(json.dumps(summary))
        with patch('upload_market_view_to_r2.upload_market_view') as upload:
            with self.assertRaisesRegex(ValueError, 'daily_delivery_pdf_omissions_missing'):
                publisher.deliver(self.context, self.root / 'invalid', acceptance_only=True,
                                  force_fallback=True, runner=corrupt_summary)
        upload.assert_not_called()
        self.assertFalse((self.root / 'invalid/delivery-result.json').exists())

    def test_unusable_source_does_not_remove_healthy_sibling(self):
        good, bad = self.root / 'good', self.root / 'bad'
        good.mkdir()
        bad.mkdir()
        (good / 'source_mineru.md').write_text('Market earnings recovered strongly as demand increased across industrial sectors and operating margins improved. '
            'Consumer spending is expected to increase as household income rises across the economy.')
        (bad / 'source_mineru.md').write_text('Contact us. Legal disclosure.')
        reasons = {}
        result = publisher.usable_excerpts({'good': {'directory': good}, 'bad': {'directory': bad}}, reasons)
        self.assertEqual({'good'}, set(result))
        self.assertEqual('no_substantive_source_text', reasons['bad'])


if __name__ == '__main__':
    unittest.main()
