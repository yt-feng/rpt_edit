"""Exercise the manual recovery entry using real plans, archives and an in-memory bucket."""
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

import publish_recovered_customer_content as subject
from publish_customer_content import PREFIX, digest
from test_publish_customer_content import MemoryR2, StorageError

DAILY = '123'
RECOVERY = '456'
DATE = '261012'
SHA = 'a' * 40
ROOT = '_private-workflow-handoff/xhs/123/261012/article-recovery-456'
SOURCE = '_private-workflow-handoff/xhs-recovery/123/261012/' + 'b' * 64 + '/articles'
REPORT = 'c' * 24
ORIGINAL = b'%PDF-1.4 Original'
TRANSLATED = b'%PDF-1.4\n' + b'a' * 1500 + b'\n%%EOF'
TITLE = 'Outlook ' + 'research ' * 17 + 'forecast'


class RecoveryTests(unittest.TestCase):
    def archive(self, key, entries):
        out = io.BytesIO()
        with tarfile.open(fileobj=out, mode='w:gz') as tar:
            for name, raw in entries.items():
                if not isinstance(raw, bytes):
                    raw = json.dumps(raw).encode()
                entry = tarfile.TarInfo(name)
                entry.size = len(raw)
                tar.addfile(entry, io.BytesIO(raw))
        data = out.getvalue()
        self.client.put_object(Bucket='bucket', Key=key, Body=data, Metadata={'sha256': digest(data)})

    def setUp(self):
        self.enterContext(patch.dict(os.environ, R2_OBJECT_PREFIX='reports'))
        self.client = MemoryR2()
        self.client.put_object(Bucket='bucket', Key=f'reports/{REPORT}.pdf', Body=ORIGINAL)
        self.catalog = [dict(id=REPORT, title=TITLE, date_folder=DATE)]
        name = '01-' + TITLE + '.pdf'
        row = dict(directory='sample', source_pdf=name, content_sha256=digest(ORIGINAL))
        article = dict(source_run_id=DAILY, source_execution_sha=SHA, reports=[row])
        receipt = dict(source_run_id=DAILY, date_folder=DATE, source_report_count=1,
                       article_receipt_sha256=digest(json.dumps(article).encode()))
        self.generation = dict(receipt, manifest_sha256='b' * 64)
        self.mocks = {}
        for method, value in [('original_daily', dict(head_sha=SHA)), ('original_limit', 'all'),
                              ('delivery_receipt', receipt), ('generation_receipt', self.generation),
                              ('validate_articles', article)]:
            self.mocks[method] = self.enterContext(patch.object(subject.recovery, method, return_value=value))
        entries = {subject.recovery.RECEIPT: article, 'sample/status.json': {'source_pdf': name},
                   'sample/source_mineru.md': b'Data', 'sample/wechat_article.md': b'Source article'}
        self.archive(SOURCE + '/shard_0.tar.gz', entries)
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / DATE
            subject.publisher.download_bounded(self.client, 'bucket', SOURCE + '/shard_0.tar.gz', folder / 'shard_0')
            self.plan = subject.shards.create_plan(folder, 'all', 1, SOURCE)
        self.plan.pop('plan_sha256')
        self.plan['article_receipt_sha256'] = receipt['article_receipt_sha256']
        self.plan['plan_sha256'] = digest(json.dumps(self.plan, sort_keys=True).encode())
        self.archive(ROOT + '/translation-plan.tar.gz', {'plan.json': self.plan})
        self.status = dict(self.plan['reports'][0], source_title=Path(name).stem[:140],
                           source_report_dir='input/shard_0/sample', pdf='portal_translated_report_01.pdf',
                           translated_pdf_sha256=digest(TRANSLATED),
                           wechat_edition_files={'translated.md': digest(b'Translation'),
                                                 'source_clean.md': digest(b'Data'),
                                                 'wechat_article.md': digest(b'UNRELATED')})
        self.summary = dict(plan_sha256=self.plan['plan_sha256'], successful_count=1, failures=[],
                            reports=[dict(global_index=1, output_dir='out/01-result')])

    def prepare(self, suffix=''):
        base = 'portal_translated_reports/261012/'
        prefix = base + '01-result/'
        self.archive(ROOT + suffix + '/translated_0.tar.gz', {
            base + 'translation_shard_0.json': self.summary, prefix + 'translation_status.json': self.status,
            prefix + 'translated.md': b'Translation', prefix + self.status['pdf']: TRANSLATED,
            prefix + 'status.json': {'source_pdf': 'UNRELATED'}, base + 'extra/translated.md': b'UNRELATED',
            prefix + 'source_clean.md': b'Data',
            **({prefix + 'wechat_article.md': b'UNRELATED'} if 'wechat_edition_files' in self.status else {})})

    def publish(self):
        return subject.publish(self.client, 'bucket', Mock(), DAILY, RECOVERY, DATE, SHA, self.catalog)

    def test_complete_selection_and_idempotent_retry(self):
        self.prepare()
        for _ in range(2):
            result = self.publish()
            self.assertEqual((result['verified_pdfs'], result['reports'], result['verified_originals']), (1, 1, 1))
        manifest = json.loads(self.client.rows[f'{PREFIX}/reports/{REPORT}/manifest.json'][0])
        self.assertEqual(len(manifest['artifacts']), 7)
        self.assertEqual({row['sha256'] for row in manifest['artifacts'] if row['kind'] == 'pdf'}, {digest(TRANSLATED)})
        data = b''.join(value[0] for key, value in self.client.rows.items() if key.startswith(PREFIX))
        self.assertIn(b'Source article', data)
        self.assertNotIn(b'UNRELATED', data)
        self.assertNotIn(ORIGINAL, data)
        self.mocks['original_limit'].assert_called_with(unittest.mock.ANY, {'head_sha': SHA}, source_count=1)

    def test_individual_report_only_when_whole_slot_is_absent(self):
        self.prepare('/by-report/1')
        self.assertEqual(self.publish()['verified_pdfs'], 1)

    def reject(self, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            self.publish()
        self.assertFalse(any(key.startswith(PREFIX) for key in self.client.rows))

    def test_missing_slot_writes_nothing(self):
        with self.assertRaises(StorageError):
            self.publish()
        self.assertFalse(any(key.startswith(PREFIX) for key in self.client.rows))

    def test_misbound_original_or_ambiguous_catalog(self):
        self.prepare()
        self.catalog.append(dict(self.catalog[0], id='d' * 24))
        self.reject('ambiguous')
        self.catalog.pop()
        self.client.put_object(Bucket='bucket', Key=f'reports/{REPORT}.pdf', Body=b'%PDF-wrong')
        self.reject('catalog_pdf_changed')

    def test_invalid_slot_does_not_fall_back(self):
        self.prepare('/by-report/1')
        self.summary['plan_sha256'] = '0' * 64
        self.prepare()
        self.reject('original plan')

    def test_delivery_generation_and_original_scope_must_match(self):
        self.prepare()
        self.mocks['original_limit'].return_value = '2'
        self.reject('plan_mismatch')
        self.generation['article_receipt_sha256'] = '0' * 64
        self.reject('receipts_disagree')
        self.mocks['delivery_receipt'].side_effect = ValueError('no delivery')
        self.reject('no delivery')

    def test_missing_pdf_digest_and_changed_markdown_fail_closed(self):
        self.status.pop('wechat_edition_files')
        self.status['wechat_skip_reason'] = subject.SKIP_REASON
        self.status['translated_markdown_sha256'] = '0' * 64
        self.prepare()
        self.reject('markdown_mismatch')
        self.status['translated_markdown_sha256'] = digest(b'Translation')
        self.status.pop('translated_pdf_sha256')
        self.prepare()
        self.reject('pdf_mismatch')

    def test_edited_render_output_cannot_replace_the_original_delivery(self):
        self.status['wechat_edition_files']['translated.md'] = '0' * 64
        self.prepare()
        self.reject('changed after generation')

    def test_renderer_identity_and_pdf_must_match(self):
        self.status['translated_pdf_sha256'] = '0' * 64
        self.prepare()
        self.reject('pdf_mismatch')
        self.status['source_title'] = 'Different source'
        self.prepare()
        self.reject('source_changed')


if __name__ == '__main__':
    unittest.main()
