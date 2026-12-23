#!/usr/bin/env python3
"""Per-report ready handoffs preserve the real producer's success semantics."""
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import sys
import subprocess
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zipfile

import finalize_outputs as finalize
import pdf_to_xhs_batch as producer
import postprocess_podcast as postprocess
import private_workflow_handoff as handoff
import package_publish_ready_outputs as packaging
import progressive_wechat_ready as ready
import run_pdf_to_xhs_in_batches as wrapper
import sensitive_content_guard as guard
import wechat_editorial_binding as binding
from test_progressive_wechat_workflow import workflow


class ReadyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.pdf = self.root / '0001-01-BIS-source.pdf'; self.pdf.write_bytes(b'exact original PDF')
        self.out = self.root / 'shard_0'; self.out.mkdir()
        self.item = self.out / producer.slug(self.pdf.name); self.item.mkdir()
        self.manifest = self.root / 'selected_to_process_manifest.json'
        self.manifest.write_text(json.dumps([{'name': 'BIS-source.pdf', 'process_local_path': str(self.root / '01-BIS-source.pdf'),
            'content_sha256': ready.sha256(self.pdf.read_bytes())}]))
        self.source_map = self.root / 'mineru-source-map.json'
        self.source_map.write_text(json.dumps({'schema': 1, 'files': {self.pdf.name: {
            'source': '01-BIS-source.pdf', 'sha256': ready.sha256(self.pdf.read_bytes()), 'size': self.pdf.stat().st_size}}}))
        self.env = {'DAILY_PROGRESSIVE_WECHAT_READY': 'true', 'GITHUB_ACTIONS': 'true',
            'GITHUB_REPOSITORY': 'owner/reports', 'GITHUB_REF': 'refs/heads/main',
            'GITHUB_WORKFLOW_REF': f'owner/reports/{ready.WORKFLOW}@refs/heads/main',
            'GITHUB_EVENT_NAME': 'workflow_dispatch', 'GITHUB_RUN_ID': '123', 'GITHUB_SHA': 'a' * 40,
            'DATE_FOLDER': '261116', 'PROGRESSIVE_WECHAT_MANIFEST': str(self.manifest),
            'PROGRESSIVE_WECHAT_FINALIZE_API_KEY': 'test-finalize-key', 'GH_TOKEN': 'test-token', 'R2_BUCKET': 'private'}
        self.args = SimpleNamespace(model='deepseek-flash', deepseek_base_url='https://api.deepseek.com', mineru_source_map=str(self.source_map))
        title = '国际清算银行：企业交付数量出现变化'
        (self.item / 'source_mineru.md').write_text('Original extraction remains immutable.\n')
        (self.item / 'wechat_article.md').write_text(f'# {title}\n\n企业交付保持稳定。\n')
        self.status = {'source_pdf': str(self.pdf), 'original_pdf_sha256': ready.sha256(self.pdf.read_bytes()),
            'wechat_article': 'wechat_article.md', 'wechat_title': title,
            'wechat_title_source': 'source_filename_weighted_finetune', 'wechat_editorial_model': self.args.model,
            'wechat_title_decision': {'needs_model_repair': False, 'selected_quality_issues': [],
                                     'final_title_after_wording_guard': title}}
        self.assertTrue(binding.bind_generated_article(self.item, self.status))
        (self.item / 'status.json').write_text(json.dumps(self.status, ensure_ascii=False))

    def snapshot(self):
        return {p.relative_to(self.out).as_posix(): p.read_bytes() for p in self.out.rglob('*') if p.is_file()}

    def publish(self, upload=None):
        with patch.object(ready, 'bounded_r2_client', return_value=object()), \
                patch.object(handoff, 'upload_directory', side_effect=upload) as uploaded, \
                patch.object(ready.requests, 'post', return_value=SimpleNamespace(status_code=204)) as post, \
                patch.object(guard, 'free_api_check', return_value={'hit': False, 'hits': [], 'errors': []}), \
                patch.object(postprocess, 'find_original_images', return_value=['assets/chart.png']), \
                patch.object(postprocess, 'call_deepseek', side_effect=AssertionError('No additional copy')), \
                patch.object(finalize, 'generate_zhihu_for_item', side_effect=AssertionError('No early Zhihu')):
            ready.publish_ready(self.pdf, self.item, self.args, env=self.env)
        return uploaded, post

    def flash_edition(self):
        from PIL import Image
        import wechat_flash_reading as writer
        from wechat_flash_producer import title_metadata
        from test_wechat_flash_reading import EXAMPLE, USAGE

        image = self.item / 'chart.png'
        Image.new('RGB', (25, 25), color='blue').save(image)
        with patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER=''), patch.object(writer, '_respond', return_value=(EXAMPLE, USAGE)):
            receipt = writer.generate_reading(source_text=(self.item / 'source_mineru.md').read_text(),
                source_title='客户订单', institution='高盛', as_of='2026-12-10', api_key='test',
                figures=[dict(path=image, context='Figure 1. Customer orders')], report_dir=self.item,
                source_id=self.status['original_pdf_sha256'])
        (self.item / 'wechat_article.md').write_text(receipt['markdown'])
        self.status.update(title_metadata(receipt))
        self.assertTrue(binding.bind_generated_article(self.item, self.status))
        (self.item / 'status.json').write_text(json.dumps(self.status))
        return receipt

    def test_flash_preserves_original_body_figures_and_named_title_through_full_shard(self):
        receipt = self.flash_edition()
        figure = receipt['figures'][0]
        expected = (self.item / figure['path']).read_bytes()
        def verify_ready(directory, *args, **kwargs):
            self.assertEqual((directory / 'wechat_article.md').read_text(), receipt['markdown'])
            self.assertEqual((directory / figure['path']).read_bytes(), expected)
            self.assertEqual(binding.read_bound_article(directory).title, receipt['title'])
            self.assertEqual(json.loads((directory / 'status.json').read_bytes())['wechat_flash_guard']['state'], 'passed')
        self.publish(verify_ready)
        with patch.object(guard, 'free_api_check', side_effect=AssertionError('checked article')), \
                patch.object(guard, 'deepseek_rewrite', side_effect=AssertionError('unchecked rewrite')):
            ready.prepare_article(self.out, self.item, self.args)
        verify_ready(self.item)
        (self.item / figure['path']).write_bytes(b'invalid original')
        self.assertIsNone(binding.read_bound_article(self.item))

    def test_flash_hard_exclusion_sticks_to_source_through_fallback(self):
        from test_wechat_flash_reading import EXAMPLE
        with patch('test_wechat_flash_reading.EXAMPLE', EXAMPLE.replace('库存见底', '北京库存见底')):
            receipt = self.flash_edition()
        with patch.object(guard, 'free_api_check') as api, patch.object(guard, 'deepseek_rewrite') as rewrite, \
                patch.object(handoff, 'upload_directory') as upload:
            with self.assertRaisesRegex(ValueError, 'guard_failed'):
                ready.publish_ready(self.pdf, self.item, self.args, env=self.env)
            self.assertIsNone(binding.read_bound_article(self.item))
            self.assertEqual((self.item / 'wechat_article.md').read_text(), receipt['markdown'])
            self.assertEqual(guard.guard_file(self.item / 'wechat_article.md', self.args)['error'],
                             'forbidden_title_term_beijing')
            api.assert_not_called()
            rewrite.assert_not_called()
            upload.assert_not_called()
        self.assertEqual(packaging.iter_files_for_shard(self.out, [self.item], True), [])

    def test_flash_external_review_does_not_interrupt_progressive_or_packaging(self):
        receipt = self.flash_edition()
        path = self.item / 'wechat_article.md'
        status_file = self.item / 'status.json'
        original = status_file.read_bytes()
        cases = [
            ({'hit': True, 'hits': [{'ci': '党', 'chunk_index': 1}], 'errors': []}, 'sensitive_api_hit'),
            ({'hit': False, 'hits': [], 'errors': ['Timeout']}, 'sensitive_api_unavailable'),
            (None, 'article_exceeds_screened_chunks'),
        ]
        for result, expected in cases:
            with self.subTest(reason=expected):
                status_file.write_bytes(original)
                (self.out / ready.CACHE).unlink(missing_ok=True)
                with contextlib.ExitStack() as stack:
                    if result is None:
                        stack.enter_context(patch.object(guard, 'chunks', return_value=['x'] * 21))
                    api = stack.enter_context(patch.object(guard, 'free_api_check', return_value=result))
                    rewrite = stack.enter_context(patch.object(guard, 'deepseek_rewrite'))
                    ready.prepare_article(self.out, self.item, self.args)
                    ready.prepare_article(self.out, self.item, self.args)
                self.assertEqual(api.call_count, int(result is not None))
                rewrite.assert_not_called()
                proof = json.loads(status_file.read_bytes())['wechat_flash_guard']
                self.assertEqual((proof['state'], proof['review']['reason']), ('passed', expected))
                self.assertEqual(binding.read_bound_article(self.item).article, receipt['markdown'])
                self.assertIn(path, packaging.iter_files_for_shard(self.out, [self.item], True))

    def test_package_flash_without_http_dependencies(self):
        receipt = self.flash_edition()
        for report, state, reason in [
            (self.item, 'passed', ''),
            (shutil.copytree(self.item, self.out / 'legacy'), 'blocked', 'sensitive_api_hit'),
            (shutil.copytree(self.item, self.out / 'excluded'), 'blocked', 'local_exclusion'),
        ]:
            proof = {'state': state, 'reason': reason, 'markdown_sha256': receipt['markdown_sha256']}
            (report / 'status.json').write_text(json.dumps({**self.status, 'wechat_flash_guard': proof}))

        # The packaging job downloads shards with boto3 and has no requests installation.
        output = self.root / 'packages'
        result = subprocess.run([sys.executable, '-B', '-E', '-S', packaging.__file__, '--date-dir', self.root,
                                 '--output-root', output], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        with zipfile.ZipFile(next(output.rglob('*.zip'))) as archive:
            articles = {Path(name).parent.name: archive.read(name).decode() for name in archive.namelist()
                        if name.endswith('/wechat_article.txt')}
        self.assertEqual(articles, {self.item.name: receipt['markdown'], 'legacy': receipt['markdown']})

    def test_flash_legacy_external_holds_rechecked_locally_with_exact_markdown(self):
        receipt = self.flash_edition()
        file = self.item / 'status.json'
        original_status = json.loads(file.read_bytes())
        for state,reason in [('blocked', 'sensitive_api_hit'), ('unavailable', 'sensitive_api_unavailable')]:
            status = {**original_status, 'wechat_flash_guard': {'state': state, 'reason': reason,
                       'policy_version': 2, 'markdown_sha256': receipt['markdown_sha256']}}
            file.write_text(json.dumps(status))
            with patch.object(guard, 'free_api_check') as api:
                self.assertIsNotNone(binding.read_bound_article(self.item))
                result = guard.refresh_flash_advisory(self.item)
                self.assertEqual(result['wechat_flash_guard']['state'], 'passed')
                self.assertEqual(result['wechat_flash_guard']['review'], {'reason': reason})
                self.assertEqual(json.loads(file.read_bytes()), result)
                api.assert_not_called()
        for source, expected in [('北京数据.pdf', 'forbidden_title_term_beijing'), ('Jefferies outlook.pdf', 'jefferies_report')]:
            file.write_text(json.dumps({**status, 'source_pdf':source}))
            self.assertEqual(guard.refresh_flash_advisory(self.item)['wechat_flash_guard']['reason'], expected)
        file.write_text(json.dumps(status))
        (self.item / 'wechat_article.md').write_text(receipt['markdown'] + 'changed')
        self.assertEqual(guard.refresh_flash_advisory(self.item)['wechat_flash_guard']['reason'], 'flash_receipt_invalid')

    def test_policy_skip_notifies_without_creating_or_finalizing_an_article(self):
        (self.item / 'wechat_article.md').unlink()
        raw = b'Source cites Jefferies.'
        (self.item / 'source_mineru.md').write_bytes(raw)
        self.status.pop('wechat_article')
        self.status.pop('wechat_editorial_binding')
        self.status.update(wechat_skip_reason='jefferies_report', wechat_skip_evidence={
            'field': 'source', 'matched_text': 'Jefferies', 'source_sha256': ready.sha256(raw)})
        (self.item / 'status.json').write_text(json.dumps(self.status))
        def assert_no_article(directory, key, **kwargs):
            self.assertFalse((directory / 'wechat_article.md').exists())
            self.assertTrue((directory / 'progressive_source.json').is_file())
        with patch.object(ready, 'prepare_article') as prepare:
            uploaded, post = self.publish(assert_no_article)
            prepare.assert_not_called()
            uploaded.assert_called_once()
            post.assert_called_once()

    def test_ready_archive_binds_original_manifest_and_body_before_single_notification(self):
        originals = (self.item / 'source_mineru.md').read_bytes()
        captured = {}
        def upload(source, key, **kwargs):
            archive = self.root / 'ready.tar.gz'; handoff.create_archive(source, archive)
            with tarfile.open(archive) as opened:
                captured['names'] = opened.getnames()
                captured['identity'] = json.load(opened.extractfile('progressive_source.json'))
                captured['article'] = opened.extractfile('wechat_article.md').read().decode()
            captured['key'] = key
            self.assertIsNotNone(binding.read_bound_article(source))
        uploaded, post = self.publish(upload)
        uploaded.assert_called_once(); post.assert_called_once()
        identity = captured['identity']
        self.assertEqual(identity, {'schema_version': 1, 'source_run_id': '123', 'source_execution_sha': 'a' * 40,
            'date_folder': '261116', 'source_pdf': '01-BIS-source.pdf', 'content_sha256': ready.sha256(self.pdf.read_bytes()),
            'manifest_sha256': ready.sha256(self.manifest.read_bytes())})
        source_id = ready.sha256(('01-BIS-source.pdf\0' + identity['content_sha256']).encode())
        self.assertEqual(captured['key'], f'_private-workflow-handoff/xhs-ready/123/261116/source_{source_id}.tar.gz')
        self.assertIn('assets/chart.png', captured['article'])
        self.assertIn('For informational purposes only.', captured['article'])
        self.assertIn('status.json', captured['names'])
        self.assertFalse(any(name.startswith(self.item.name + '/') for name in captured['names']))
        self.assertEqual((self.item / 'source_mineru.md').read_bytes(), originals)
        self.assertIsNotNone(binding.read_bound_article(self.item))
        self.assertEqual(post.call_args.kwargs['json'], {'ref': 'main', 'inputs': {'source_run_id': '123', 'date_folder': '261116'}})
        self.assertFalse(post.call_args.kwargs['allow_redirects'])
        self.assertEqual(post.call_args.kwargs['timeout'], (5, 15))

    def test_full_shard_repeat_preserves_binding_and_reuses_the_paid_guard_cache(self):
        self.publish()
        with patch.object(postprocess, 'find_original_images', return_value=['assets/chart.png']), \
                patch.object(guard, 'free_api_check', side_effect=AssertionError('already checked')) as api:
            ready.prepare_article(self.out, self.item, self.args)
        api.assert_not_called()
        self.assertIsNotNone(binding.read_bound_article(self.item))

    def test_barclays_ready_then_full_finalizer_preserves_private_proofs_and_sanitizes_public_copy(self):
        original_name = '01-Barclays-source.pdf'
        self.pdf = self.pdf.rename(self.root / ('0001-' + original_name))
        self.item = self.item.rename(self.out / producer.slug(self.pdf.name))
        title = 'BARC：企业交付数量出现变化'
        self.status.update(source_pdf=str(self.pdf), wechat_title=title,
            wechat_title_decision={'needs_model_repair': False, 'selected_quality_issues': [],
                'final_title_after_wording_guard': title, 'original_filename': original_name})
        (self.item / 'wechat_article.md').write_text(f'# {title}\n\nBarclays Research 记录了交付数据。\n')
        self.assertTrue(binding.bind_generated_article(self.item, self.status))
        (self.item / 'status.json').write_text(json.dumps(self.status, ensure_ascii=False))
        self.source_map.write_text(json.dumps({'schema': 1, 'files': {self.pdf.name: {
            'source': original_name, 'sha256': ready.sha256(self.pdf.read_bytes()), 'size': self.pdf.stat().st_size}}}))
        self.manifest.write_text(json.dumps([{'name': 'Barclays-source.pdf',
            'process_local_path': str(self.root / original_name), 'content_sha256': ready.sha256(self.pdf.read_bytes())}]))
        proof = self.item / 'source_original_figures.json'
        proof.write_text(json.dumps({'original_name': original_name, 'caption': 'Barclays original evidence'}))
        local_manifest = self.out / 'selected_to_process_manifest.json'
        local_manifest.write_bytes(self.manifest.read_bytes())
        proof_bytes, manifest_bytes = proof.read_bytes(), local_manifest.read_bytes()
        before_decision = dict(self.status['wechat_title_decision'])
        self.assertFalse(finalize.sanitize_file(proof))
        self.publish()
        self.assertIsNotNone(binding.read_bound_article(self.item))
        self.assertEqual(proof.read_bytes(), proof_bytes)
        argv = ['finalize', '--output-dir', str(self.out), '--model', self.args.model,
                '--deepseek-base-url', self.args.deepseek_base_url]
        with patch.object(postprocess, 'find_original_images', return_value=['assets/chart.png']), \
                patch.object(finalize, 'call_deepseek', return_value='# 交付分析\n\nBarclays Research 记录了交付数据。\n') as model, \
                patch.object(guard, 'free_api_check', return_value={'hit': False, 'hits': [], 'errors': []}) as free_api, \
                patch.object(sys, 'argv', argv), contextlib.redirect_stdout(io.StringIO()):
            postprocess.process_item(self.item, postprocess.build_arg_parser().parse_args([]))
            self.assertEqual(finalize.main(), 0)
        model.assert_called_once()  # Existing full-shard Zhihu still runs.
        free_api.assert_called_once()  # Only new Zhihu copy; WeChat reuses its receipt.
        after = json.loads((self.item / 'status.json').read_bytes())
        self.assertEqual(after['source_pdf'], str(self.pdf))
        self.assertEqual(after['wechat_title'], title)
        self.assertEqual(after['wechat_title_decision'], before_decision)
        self.assertEqual(after['original_pdf_sha256'], self.status['original_pdf_sha256'])
        self.assertIsNotNone(binding.read_bound_article(self.item))
        self.assertEqual(proof.read_bytes(), proof_bytes)
        self.assertEqual(local_manifest.read_bytes(), manifest_bytes)
        for path in (self.item / 'wechat_article.md', self.item / 'zhihu_article.md'):
            self.assertNotIn('Barclays', path.read_text())
            self.assertIn('BARC', path.read_text())
            self.assertTrue(packaging.include_report_file(path, True))
        for path in (self.item / 'status.json', proof, local_manifest):
            self.assertFalse(packaging.include_report_file(path, True))

    def test_original_hash_status_and_manifest_must_all_agree_before_any_work(self):
        original_status = (self.item / 'status.json').read_bytes()
        for change in ('pdf', 'status', 'manifest', 'producer', 'article'):
            with self.subTest(change=change), patch.object(ready, 'prepare_article') as prepare, \
                    patch.object(handoff, 'upload_directory') as upload, patch.object(ready.requests, 'post') as post:
                before_pdf, before_manifest = self.pdf.read_bytes(), self.manifest.read_bytes()
                before_article = (self.item / 'wechat_article.md').read_bytes()
                env = dict(self.env)
                if change == 'pdf': self.pdf.write_bytes(b'different original')
                if change == 'status':
                    (self.item / 'status.json').write_text(json.dumps({**self.status, 'original_pdf_sha256': 'b' * 64}))
                if change == 'manifest': self.manifest.write_text('[]')
                if change == 'producer': env['GITHUB_REF'] = 'refs/heads/untrusted'
                if change == 'article': (self.item / 'wechat_article.md').write_text('Changed outside producer')
                with self.assertRaises(ValueError): ready.publish_ready(self.pdf, self.item, self.args, env=env)
                prepare.assert_not_called(); upload.assert_not_called(); post.assert_not_called()
                self.pdf.write_bytes(before_pdf); self.manifest.write_bytes(before_manifest)
                (self.item / 'status.json').write_bytes(original_status)
                (self.item / 'wechat_article.md').write_bytes(before_article)

    def test_daily_and_manual_dates_accept_real_six_or_eight_digit_dates_only(self):
        for day in ('261116', '20261116'):
            self.assertEqual(ready.source_identity(self.pdf, self.item, self.args,
                {**self.env, 'DATE_FOLDER': day})['date_folder'], day)
        for day in ('261399', '20261399', '../261116'):
            with self.assertRaises(ValueError):
                ready.source_identity(self.pdf, self.item, self.args, {**self.env, 'DATE_FOLDER': day})

    def test_guard_import_error_api_error_and_broken_binding_leave_originals_unchanged(self):
        for failure in ('import', 'api', 'binding'):
            with self.subTest(failure=failure), contextlib.ExitStack() as stack:
                before = self.snapshot()
                stack.enter_context(patch.object(ready, 'bounded_r2_client', return_value=object()))
                upload = stack.enter_context(patch.object(handoff, 'upload_directory'))
                stack.enter_context(patch.object(guard, 'free_api_check', return_value={
                    'hit': False, 'hits': [], 'errors': ['unavailable'] if failure == 'api' else []}))
                if failure == 'import': stack.enter_context(patch.object(finalize, 'run_sensitive_guard', None))
                if failure == 'binding': stack.enter_context(patch.object(binding, 'advance_binding', return_value=False))
                with self.assertRaises(ValueError): ready.publish_ready(self.pdf, self.item, self.args, env=self.env)
                upload.assert_not_called()
                self.assertEqual(self.snapshot(), before)

    def test_unknown_notification_never_reposts_or_prints_exception_payload(self):
        for error in (RuntimeError('private-body-token'), SystemExit('private-body-token')):
            output = io.StringIO()
            with patch.dict(os.environ, self.env, clear=True), \
                    patch.object(ready, 'publish_ready', side_effect=error) as publish, \
                    contextlib.redirect_stdout(output):
                ready.try_publish_ready(self.pdf, self.item, self.args)
            publish.assert_called_once()
            self.assertNotIn('private-body-token', output.getvalue())
            self.assertIn(f'deferred ({type(error).__name__})', output.getvalue())
        with patch.object(ready.requests, 'post', side_effect=TimeoutError('private response')) as post:
            with self.assertRaises(TimeoutError):
                ready.notify_publisher({'source_run_id': '123', 'date_folder': '261116'}, self.env)
        post.assert_called_once()

    def test_failed_r2_upload_does_not_notify_and_keeps_valid_source_for_shard_fallback(self):
        with self.assertRaisesRegex(RuntimeError, 'upload unavailable'):
            self.publish(lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError('upload unavailable')))
        self.assertIsNotNone(binding.read_bound_article(self.item))
        self.assertFalse(json.loads((self.item / 'status.json').read_bytes()).get('error'))

    def test_actual_wrapper_source_map_and_primary_cli_emit_the_pre_staging_source_identity(self):
        original_dir = self.root / 'selected'; original_dir.mkdir()
        original = original_dir / '01-BIS-source.pdf'; original.write_bytes(self.pdf.read_bytes())
        self.manifest.write_text(json.dumps([{'name': 'BIS-source.pdf', 'process_local_path': str(original),
            'content_sha256': ready.sha256(original.read_bytes())}]))
        args = producer.build_arg_parser().parse_args(['--input-dir', str(original_dir), '--output-dir', str(self.out)])
        identities = []
        def generation(pdf, row, output, args):
            self.assertNotEqual(pdf.name, original.name)
            item = output / producer.slug(pdf.name)
            item.mkdir(exist_ok=True)
            (item / 'source_mineru.md').write_text('Source text')
            (item / 'wechat_article.md').write_text('# ' + self.status['wechat_title'] + '\n\n企业交付稳定。\n')
            status = {**self.status, 'source_pdf': str(pdf)}
            self.assertTrue(binding.bind_generated_article(item, status))
            (item / 'status.json').write_text(json.dumps(status, ensure_ascii=False))
            return status
        def child(cmd, outcome_path, **kwargs):
            with patch.object(sys, 'argv', cmd[1:]):
                return subprocess.CompletedProcess(cmd, producer.main()), 1
        def upload(path, key, **kwargs):
            identities.append(json.loads((path / 'progressive_source.json').read_bytes()))
        with patch.dict(os.environ, {**self.env, 'MINER_U': 'test'}, clear=True), \
                patch.object(wrapper, 'run_pending_task_attempts', side_effect=child), \
                patch.object(producer, 'from_environment', return_value=SimpleNamespace(scope='dropbox')), \
                patch('institution_original_cache.preserve_sources'), \
                patch.object(producer, 'run_source_batch', side_effect=lambda ledger, sources, **kw: (
                    {path: {'state': 'done'} for path, name in sources}, {'ready_for_generation': True, 'pending': 0, 'failed': 0})), \
                patch.object(producer, 'result_cache_contexts', return_value=(None, {})), \
                patch.object(producer, 'process_pdf', side_effect=generation), \
                patch.object(ready, 'bounded_r2_client', return_value=object()), \
                patch.object(handoff, 'upload_directory', side_effect=upload), \
                patch.object(ready.requests, 'post', return_value=SimpleNamespace(status_code=204)) as post, \
                patch.object(guard, 'free_api_check', return_value={'hit': False, 'hits': [], 'errors': []}), \
                contextlib.redirect_stdout(io.StringIO()):
            result = wrapper.run_batch(1, [(1, original)], args)
        self.assertEqual(result['returncode'], 0)
        self.assertEqual(len(identities), 1)
        self.assertEqual(identities[0]['source_pdf'], original.name)
        self.assertEqual(identities[0]['manifest_sha256'], ready.sha256(self.manifest.read_bytes()))
        post.assert_called_once()

    def test_finalize_credentials_restore_after_error_without_touching_generation_context(self):
        with patch.dict(os.environ, {'DEEPSEEK_API_KEY': 'notes-key', 'DEEPSEEK_USAGE_STAGE': 'report-notes'}):
            with self.assertRaises(RuntimeError):
                with ready.finalize_environment(self.env):
                    self.assertEqual(os.environ['DEEPSEEK_API_KEY'], 'test-finalize-key')
                    raise RuntimeError('stop')
            self.assertEqual(os.environ['DEEPSEEK_API_KEY'], 'notes-key')
            self.assertEqual(os.environ['DEEPSEEK_USAGE_STAGE'], 'report-notes')

    def test_real_primary_cli_calls_hook_after_success_and_keeps_success_after_hook_error(self):
        argv = ['producer', '--input-dir', str(self.root), '--output-dir', str(self.out), '--mineru-source-map', str(self.source_map)]
        for enabled, status, calls, result in ((True, self.status, 1, 0), (False, self.status, 0, 0),
                                             (True, {'error': 'generation failed'}, 0, 2)):
            with self.subTest(enabled=enabled, result=result), patch.object(sys, 'argv', argv), \
                    patch.dict(os.environ, {'MINER_U': 'test', 'DAILY_PROGRESSIVE_WECHAT_READY': str(enabled).lower()}, clear=True), \
                    patch.object(producer, 'find_pdfs', return_value=[self.pdf]), \
                    patch.object(producer, 'from_environment', return_value=SimpleNamespace(scope='dropbox')), \
                    patch('institution_original_cache.preserve_sources'), \
                    patch.object(producer, 'run_source_batch', return_value=({self.pdf: {'state': 'done'}},
                        {'ready_for_generation': True, 'pending': 0, 'failed': 0})), \
                    patch.object(producer, 'result_cache_contexts', return_value=(None, {})), \
                    patch.object(producer, 'process_pdf', return_value=status), \
                    patch.object(ready, 'try_publish_ready', side_effect=RuntimeError('private details')) as hook, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(producer.main(), result)
                self.assertEqual(hook.call_count, calls)
                self.assertEqual(json.loads((self.out / 'summary.json').read_bytes()), [status])

    def test_daily_only_opt_in_keeps_full_shard_and_all_other_features(self):
        daily = workflow('dropbox-latest-pdf-to-xhs-sharded.yml')
        steps = daily['jobs']['process-shard']['steps']
        generate = next(step for step in steps if step.get('name') == 'Generate shard outputs')
        env = generate['env']
        self.assertEqual(env['GH_TOKEN'], '${{ github.token }}')
        self.assertIn("wechat_draft_source == 'xhs_notes'", env['DAILY_PROGRESSIVE_WECHAT_READY'])
        self.assertIn("wechat_freepublish != 'true'", env['DAILY_PROGRESSIVE_WECHAT_READY'])
        self.assertEqual(env['PROGRESSIVE_WECHAT_MANIFEST'], '_selected_macro_manifest/selected_to_process_manifest.json')
        self.assertIn('DEEPSEEK_FINALIZE_API_KEY', env['PROGRESSIVE_WECHAT_FINALIZE_API_KEY'])
        names = [step.get('name') for step in steps]
        for name in ('Attach original images without additional copy generation', 'Finalize shard outputs',
                     'Wake short progressive WeChat publisher'):
            self.assertGreater(names.index(name), names.index('Generate shard outputs'))


if __name__ == '__main__':
    unittest.main()
