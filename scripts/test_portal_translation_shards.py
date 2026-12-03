#!/usr/bin/env python3
"""Verify full report coverage, private checkpoint isolation and merge contracts."""
from __future__ import annotations

import json
import hashlib
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock

import build_portal_translated_reports as reports
import portal_translation_shards as shards
from report_extraction_source import ocr_markdown_from_pages
from private_workflow_handoff import SHARD_KEY_RE


class TranslationShardTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.date = self.root / 'sources' / '260919'
        self.date.mkdir(parents=True)

    def tearDown(self):
        self.temp.cleanup()

    def sources(self, count):
        for index in range(count):
            # Same report basename in different raw shards must still produce
            # different globally indexed output directories and PDF filenames.
            directory = self.date / f'shard_{index // 5}' / f'report-{index % 5}'
            directory.mkdir(parents=True)
            (directory / 'source_mineru.md').write_text(f'Public fixture {index}. Revenue was 10%.')

    def save_plan(self, plan):
        path = self.root / 'plan.json'
        shards.write_json(path, plan)
        return path

    def outputs(self, plan):
        source_root = self.root / 'outputs'
        for shard_index in range(plan['shard_count']):
            worker = source_root / f'shard_{shard_index}'
            date_root = worker / 'portal_translated_reports' / plan['date_folder']
            items = []
            for record in shards.shard_records(plan, shard_index):
                index = record['global_index']
                name = f'{index:02d}-report'
                directory = date_root / name
                directory.mkdir(parents=True)
                pdf_name = f'portal_translated_report_{index:02d}.pdf'
                (directory / pdf_name).write_bytes(b'%PDF-' + b'0' * 1100)
                (directory / 'translated.md').write_text('公开测试译文')
                (directory / 'assets').mkdir()
                image = directory / 'assets/fig_001.png'
                image.write_bytes(b'public-image-fixture')
                (directory / 'figure_manifest.json').write_text(json.dumps([
                    {'token': '[[PORTAL_IMAGE_001]]', 'relative_path': image.name, 'path': str(image)},
                ]))
                status = {'global_index': index, 'source_report_dir': str(self.date / record['relative_dir']), 'pdf': pdf_name}
                status.update({key: record[key] for key in ('source_method', 'source_markdown', 'source_sha256', 'source_provenance_sha256') if key in record})
                shards.write_json(directory / 'translation_status.json', status)
                items.append({**status, 'output_dir': str(directory), 'pdf_path': str(directory / pdf_name)})
            shards.write_json(date_root / f'translation_shard_{shard_index}.json', {
                'plan_sha256': plan['plan_sha256'], 'successful_count': len(items), 'reports': items, 'failures': [],
            })
            logs = worker / 'translation_shard_logs'
            logs.mkdir()
            (logs / f'shard_{shard_index}.log').write_text(f'private log {shard_index}\n')
        return source_root

    def test_individual_workers_respect_selection_and_matrix_limit(self):
        self.sources(257)
        small = shards.create_plan(self.date, "61", reports_per_shard=None)
        self.assertEqual((small["reports_per_shard"], small["shard_count"]), (1, 61))
        large = shards.create_plan(self.date, reports_per_shard=None)
        self.assertEqual((large["reports_per_shard"], large["shard_count"]), (2, 129))
        self.assertEqual(shards.shard_records(large, 128)[0]["global_index"], 257)

    def test_78_reports_have_complete_disjoint_stable_global_coverage(self):
        self.sources(78)
        plan = shards.create_plan(self.date)
        self.assertEqual(plan['shard_count'], 16)
        loaded = shards.load_plan(self.save_plan(plan))
        indices = []
        for shard_index in range(16):
            records = shards.shard_records(loaded, shard_index)
            self.assertLessEqual(len(records), 5)
            indices.extend(index for index, _ in shards.selected_reports(loaded, shard_index, self.date))
        self.assertEqual(indices, list(range(1, 79)))
        self.assertEqual(plan, shards.create_plan(self.date))

    def test_institution_batch_keeps_every_global_index_and_original_source_path(self):
        import institution_translation_jobs as institution
        for n in range(1, 14):
            report = self.date / f'{n:04d}-ADB-fixture'
            report.mkdir()
            (report / 'source_mineru.md').write_text(f'Public source fixture {n}')
        with mock.patch.object(institution, 'upload_directory') as upload:
            indices = institution.stage(self.date, 'private/run/date', self.root, 13, 'all', 'adb')
            self.assertEqual(indices, list(range(13)))
            self.assertEqual(upload.call_count, 14)
            for limit, included in [('1', 'all'), ('all', 'bis')]:
                with self.assertRaisesRegex(ValueError, 'selection'):
                    institution.stage(self.date, 'private/run/date', self.root, 13, limit, included)
            self.assertEqual(upload.call_count, 14)
        plan = shards.load_plan(self.root / 'plan.json', institution=True)
        with self.assertRaisesRegex(ValueError, 'schema'):
            shards.load_plan(self.root / 'plan.json')
        merged = shards.merge_shards(plan, self.outputs(plan), self.root)
        self.assertEqual([item['global_index'] for item in merged['reports']], list(range(1, 14)))
        for worker, row in enumerate(merged['reports']):
            [(index, source)] = shards.selected_reports(plan, worker, self.date)
            self.assertEqual(row['source_report_dir'], str(source))
            self.assertEqual(row['global_index'], index)
            self.assertTrue(str(row['output_dir']).startswith('portal_translated_reports/institutions/'))
            self.assertTrue((self.root / row['pdf_path']).is_file())

    def test_global_limit_applies_before_partition(self):
        self.sources(12)
        plan = shards.create_plan(self.date, '7')
        self.assertEqual(plan['source_count'], 12)
        self.assertEqual(plan['selected_count'], 7)
        self.assertEqual([len(shards.shard_records(plan, index)) for index in range(2)], [5, 2])

    def test_source_change_after_plan_is_rejected(self):
        self.sources(6)
        plan = shards.create_plan(self.date)
        source = self.date / plan['reports'][0]['relative_dir'] / 'source_mineru.md'
        source.write_text('changed after plan')
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            shards.selected_reports(plan, 0, self.date)

    def convert_to_ocr(self, directory):
        source = directory / 'source_mineru.md'
        text = 'Public fixture. Revenue was 10%.'
        pages = [{'page': 1, 'text': text, 'text_sha256': hashlib.sha256(text.encode()).hexdigest(), 'empty_text': False, 'method': 'ocr'}]
        source.unlink()
        (directory / 'source_ocr.md').write_bytes(ocr_markdown_from_pages(pages, 1))
        raw_pages = json.dumps(pages).encode()
        (directory / 'source_ocr_pages.json').write_bytes(raw_pages)
        status = {'source_method': 'ocr', 'source_markdown': 'source_ocr.md', 'source_pdf': 'fixture.pdf',
                  'wechat_source_provenance': {'source_kind': 'ocr-synthesis', 'source_pdf': 'fixture.pdf',
                     'content_sha256': 'a' * 64,
                     'source_receipt_sha256': 'b' * 64, 'source_pages_sha256': hashlib.sha256(raw_pages).hexdigest(), 'source_report_id': 'R001'}}
        (directory / 'status.json').write_text(json.dumps(status))
        return status

    def test_mixed_plan_preserves_ocr_identity_through_materialize_and_merge(self):
        self.sources(6)
        directory = self.date / 'shard_0/report-0'
        self.convert_to_ocr(directory)
        plan = shards.load_plan(self.save_plan(shards.create_plan(self.date)))
        self.assertEqual(plan['reports'][0]['source_method'], 'ocr')
        self.assertEqual(plan['reports'][1]['source_method'], 'mineru')
        with mock.patch('private_workflow_handoff.download_directory'):
            shards.materialize(plan, 0, 'private/run/date', self.date)
        merged = shards.merge_shards(plan, self.outputs(plan), self.root / 'merged')
        self.assertEqual(merged['reports'][0]['source_method'], 'ocr')
        self.assertEqual(merged['reports'][0]['source_markdown'], 'source_ocr.md')

    def test_identical_bytes_switching_extraction_invalidates_plan_and_checkpoint(self):
        self.sources(1)
        directory = self.date / 'shard_0/report-0'
        self.convert_to_ocr(directory)
        # Equal Markdown bytes cannot make different extraction methods equal.
        ocr = shards.create_plan(self.date)
        saved_status = (directory / 'status.json').read_bytes()
        (directory / 'source_ocr.md').rename(directory / 'source_mineru.md')
        (directory / 'status.json').unlink()
        mineru = shards.create_plan(self.date)
        (directory / 'source_mineru.md').rename(directory / 'source_ocr.md')
        (directory / 'status.json').write_bytes(saved_status)
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            shards.selected_reports(mineru, 0, self.date)
        self.assertNotEqual(ocr['plan_sha256'], mineru['plan_sha256'])
        self.assertNotEqual(shards.checkpoint_scope(ocr, 0), shards.checkpoint_scope(mineru, 0))
        (directory / 'source_ocr.md').rename(directory / 'source_mineru.md')
        (directory / 'status.json').unlink()
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            shards.selected_reports(ocr, 0, self.date)

    def test_provenance_change_invalidates_ocr_plan_and_checkpoint(self):
        self.sources(1)
        directory = self.date / 'shard_0/report-0'
        status = self.convert_to_ocr(directory)
        plan = shards.create_plan(self.date)
        status['wechat_source_provenance']['source_receipt_sha256'] = 'd' * 64
        (directory / 'status.json').write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            shards.selected_reports(plan, 0, self.date)
        self.assertNotEqual(shards.checkpoint_scope(plan, 0), shards.checkpoint_scope(shards.create_plan(self.date), 0))

    def test_mislabeled_ocr_output_is_rejected_before_merge(self):
        self.sources(1)
        self.convert_to_ocr(self.date / 'shard_0/report-0')
        plan = shards.create_plan(self.date)
        root = self.outputs(plan)
        status_path = root / 'shard_0/portal_translated_reports/260919/01-report/translation_status.json'
        status = json.loads(status_path.read_text())
        status['source_method'] = 'mineru'
        status_path.write_text(json.dumps(status))
        with self.assertRaisesRegex(ValueError, 'extraction identity changed'):
            shards.merge_shards(plan, root, self.root / 'merged')
        self.assertFalse((self.root / 'merged').exists())

    def test_legacy_plan_accepts_only_original_mineru_source(self):
        self.sources(1)
        plan = shards.create_plan(self.date)
        plan['schema_version'] = 1
        for record in plan['reports']:
            for key in ('source_method', 'source_markdown', 'source_provenance_sha256'):
                del record[key]
        del plan['plan_sha256']
        plan['plan_sha256'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
        loaded = shards.load_plan(self.save_plan(plan))
        self.assertEqual(len(shards.selected_reports(loaded, 0, self.date)), 1)
        self.convert_to_ocr(self.date / 'shard_0/report-0')
        with self.assertRaisesRegex(ValueError, 'Source changed'):
            shards.selected_reports(loaded, 0, self.date)

    def test_private_scopes_are_stable_across_runs_but_worker_specific(self):
        self.sources(6)
        plan = shards.create_plan(self.date)
        self.assertEqual(shards.checkpoint_scope(plan, 0), 'dropbox-p5-n2-i0')
        self.assertNotEqual(shards.checkpoint_scope(plan, 0), shards.checkpoint_scope(plan, 1))
        self.assertEqual(shards.checkpoint_scope(plan, 1), shards.checkpoint_scope(shards.create_plan(self.date), 1))

    def test_worker_downloads_only_required_raw_source_shards(self):
        self.sources(12)
        plan = shards.create_plan(self.date)
        with mock.patch('private_workflow_handoff.download_directory') as download:
            shards.materialize(plan, 1, 'private/run/date', self.date)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(download.call_args.args[0], 'private/run/date/shard_1.tar.gz')

    def test_plan_binds_recovered_location_and_refuses_original_raw_location(self):
        self.sources(6)
        prefix = '_private-workflow-handoff/xhs-recovery/123/260919/' + 'a' * 64 + '/articles'
        plan = shards.create_plan(self.date, source_prefix=prefix)
        self.assertEqual(plan['schema_version'], 3)
        self.assertEqual(shards.load_plan(self.save_plan(plan))['source_prefix'], prefix)
        with mock.patch('private_workflow_handoff.download_directory') as download:
            with self.assertRaisesRegex(ValueError, 'prefix changed'):
                shards.materialize(plan, 0, '_private-workflow-handoff/xhs/123/260919', self.date)
            download.assert_not_called()
            shards.materialize(plan, 0, prefix, self.date)
            self.assertEqual(download.call_args.args[0], prefix + '/shard_0.tar.gz')
        changed = dict(plan, source_prefix=prefix.replace('/123/', '/124/'))
        with self.assertRaisesRegex(ValueError, 'checksum'):
            shards.load_plan(self.save_plan(changed))
        merged = shards.merge_shards(plan, self.outputs(plan), self.root / 'merged')
        self.assertEqual(merged['successful_count'], 6)

    def test_bound_source_prefix_rejects_cross_date_and_arbitrary_paths(self):
        self.sources(1)
        for prefix in ('_private-workflow-handoff/xhs/123/260920',
                       '_private-workflow-handoff/xhs/123/260919/../260918',
                       'other/123/260919', '_private-workflow-handoff/xhs-recovery/123/260919/bad/articles'):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, 'source prefix'):
                shards.create_plan(self.date, source_prefix=prefix)

    def test_results_do_not_pollute_existing_raw_shard_inventory(self):
        self.sources(6)
        plan = shards.create_plan(self.date)
        with mock.patch('private_workflow_handoff.download_directory') as download:
            shards.download_results(plan, 'private/run/date', self.root / 'results')
        for call in download.call_args_list:
            self.assertIsNone(SHARD_KEY_RE.search(call.args[0]))

    def test_exact_merge_preserves_every_pdf_and_single_legacy_summary(self):
        self.sources(12)
        plan = shards.create_plan(self.date)
        output = self.root / 'merged'
        summary = shards.merge_shards(plan, self.outputs(plan), output)
        self.assertEqual(summary['successful_count'], 12)
        date_root = output / 'portal_translated_reports' / '260919'
        self.assertEqual(len(list(date_root.rglob('portal_translated_report_*.pdf'))), 12)
        self.assertEqual(len(list(date_root.glob('translation*.json'))), 1)
        self.assertEqual([row['global_index'] for row in summary['reports']], list(range(1, 13)))
        from push_portal_translated_to_wechat_drafts import load_figure_paths
        for item in summary['reports']:
            directory = output / item['output_dir']
            self.assertEqual(load_figure_paths(directory)['[[PORTAL_IMAGE_001]]'], directory / 'assets/fig_001.png')
        progress = (output / 'portal_translated_reports_progress.log').read_text()
        for index in range(3):
            self.assertEqual(progress.count(f'private log {index}'), 1)

    def test_missing_or_incomplete_shard_never_publishes_partial_union(self):
        self.sources(6)
        plan = shards.create_plan(self.date)
        source_root = self.outputs(plan)
        summary_path = source_root / 'shard_1/portal_translated_reports/260919/translation_shard_1.json'
        summary = json.loads(summary_path.read_text())
        summary['reports'][0]['global_index'] = 1
        summary_path.write_text(json.dumps(summary))
        output = self.root / 'merged'
        with self.assertRaisesRegex(ValueError, 'incomplete or mismatches'):
            shards.merge_shards(plan, source_root, output)
        self.assertFalse(output.exists())

    def test_builder_uses_planned_global_index_and_shard_summary(self):
        self.sources(6)
        plan_path = self.save_plan(shards.create_plan(self.date))
        output = self.root / 'rendered'
        argv = ['build', '--dropbox-output-root', str(self.date.parent), '--date-folder', '260919',
                '--output-root', str(output), '--max-reports', 'all', '--report-plan', str(plan_path),
                '--translation-shard-index', '1']
        with mock.patch('sys.argv', argv), mock.patch.object(reports, 'process_report', return_value={'global_index': 6}) as process:
            self.assertEqual(reports.main(), 0)
        self.assertEqual(process.call_args.args[2], 6)
        summary = json.loads((output / '260919/translation_shard_1.json').read_text())
        self.assertEqual(summary['successful_count'], 1)
        self.assertFalse((output / '260919/translation_summary.json').exists())

    def test_single_report_resume_stays_inside_its_frozen_group(self):
        self.sources(7)
        plan_path = self.save_plan(shards.create_plan(self.date))
        output = self.root / 'rendered'
        argv = ['build', '--dropbox-output-root', str(self.date.parent), '--date-folder', '260919',
                '--output-root', str(output), '--max-reports', 'all', '--report-plan', str(plan_path),
                '--translation-shard-index', '1', '--report-global-index', '7']
        with mock.patch('sys.argv', argv), mock.patch.object(reports, 'process_report', return_value={'global_index': 7}) as process:
            self.assertEqual(reports.main(), 0)
            process.assert_called_once()
            self.assertEqual(process.call_args.args[2], 7)
            argv[-1] = '5'
            with self.assertRaisesRegex(ValueError, 'does not belong'):
                reports.main()
            process.assert_called_once()
        summary = json.loads((output / '260919/translation_shard_1.json').read_text())
        self.assertEqual(summary['reports'], [{'global_index': 7}])

    def test_soft_deadline_exits_with_retained_completed_report_summary(self):
        self.sources(5)
        plan_path = self.save_plan(shards.create_plan(self.date))
        output = self.root / 'rendered'
        handlers = []

        def register(_signum, handler):
            handlers.append(handler)

        def process(_report, _out, index, _args):
            if index == 2:
                handlers[0](None, None)
            return {'global_index': index}

        argv = ['build', '--dropbox-output-root', str(self.date.parent), '--date-folder', '260919',
                '--output-root', str(output), '--max-reports', 'all', '--report-plan', str(plan_path),
                '--translation-shard-index', '0', '--max-seconds', '1']
        with mock.patch('sys.argv', argv), mock.patch.object(reports, 'process_report', side_effect=process), \
             mock.patch.object(reports.signal, 'signal', side_effect=register), mock.patch.object(reports.signal, 'setitimer'):
            self.assertEqual(reports.main(), 1)
        summary = json.loads((output / '260919/translation_shard_0.json').read_text())
        self.assertEqual(summary['successful_count'], 1)
        self.assertEqual(summary['failures'][0]['error'], 'translation_time_budget_exhausted')

    def test_workflow_has_bounded_workers_private_handoff_and_legacy_final_artifact(self):
        workflow = (Path(__file__).parents[1] / '.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml').read_text()
        worker = re.search(r'(?ms)^  translate-report-shard:\n(.*?)(?=^  [\w-]+:\n)', workflow).group(1)
        self.assertIn('max-parallel: 8', worker)
        self.assertIn('fail-fast: false', worker)
        self.assertIn('--max-seconds 16500', worker)
        self.assertIn('--individual-workers', workflow)
        self.assertIn('private_translation_checkpoint.py render', worker)
        self.assertIn("REPORT_REUSE_RETAINED_LINES: '1'", worker)
        self.assertIn('--include-translated-pdfs', worker)
        self.assertIn('always() && steps.translation_checkpoint.outcome', worker)
        self.assertIn('audit-suffix: -shard-${{ matrix.translation_shard_index }}', worker)
        self.assertNotIn('name: portal-translated-reports-', worker)
        self.assertIn('name: portal-translated-reports-${{ needs.select-macro-reports.outputs.latest_folder }}-${{ github.run_id }}', workflow)


if __name__ == '__main__':
    unittest.main()
