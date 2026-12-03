import hashlib
import json
import subprocess
import unittest
from unittest.mock import Mock, patch

import recovered_daily_translation_plan as plans
import resume_recovered_daily_pdfs as relay


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.github = Mock(repository='example/reports')
        repo = {'full_name': self.github.repository}
        self.daily = dict(id=123, repository=repo, head_repository=repo, path=plans.DAILY, event='schedule',
                          head_branch='main', head_sha='a'*40, status='completed', conclusion='failure',
                          created_at='2026-12-02T00:00:00Z', run_attempt=1)
        self.run = dict(self.daily, id=456, path=plans.RECOVERY, event='workflow_dispatch',
                        display_title='Recover report articles 261202 from Daily 123')
        self.artifact = dict(id=7, name='recovered-pdf-source-123-261202-1', expired=False, workflow_run={'id': 456})
        self.artifacts = [self.artifact]
        self.receipt = dict(schema_version=1, source_run_id='123', date_folder='261202',
                            source_report_count=61, article_receipt_sha256='c'*64, manifest_sha256='b'*64)
        self.github.artifact.return_value = self.receipt
        self.jobs = [dict(id=i, name=name, run_id=123, head_sha='a'*40, status='completed',
                          conclusion='failure' if name == 'validate-report-delivery' else 'skipped')
                     for i, name in enumerate(('plan-portal-translated-reports', 'translate-report-shard',
                                               'build-portal-translated-reports', 'validate-report-delivery'), 1)]
        self.github.raw.return_value = b'tZ   SELECTED_COUNT: 61\ntZ   TRANSLATION_COUNT: all\n'
        self.runs = []
        self.github.api.side_effect = self.api
        self.post = self.enterContext(patch.object(relay.subprocess, 'run', side_effect=self.dispatch))
        self.enterContext(patch.object(relay.time, 'sleep'))

    def api(self, path):
        if path == 'actions/runs/123':
            return self.daily
        if path == 'actions/runs/456':
            return self.run
        if '/artifacts?' in path:
            return dict(total_count=len(self.artifacts), artifacts=self.artifacts)
        if '/attempts/1/jobs?' in path:
            return dict(total_count=len(self.jobs), jobs=self.jobs)
        if '/runs?' in path:
            return dict(total_count=len(self.runs), workflow_runs=self.runs)
        self.fail(path)

    def dispatch(self, *args, **kwargs):
        self.runs.append(dict(id=789, display_title='Replay PDF shards from recovered articles for 261202 from 123'))

    def test_failed_publication_after_complete_generation_and_duplicate_recovery(self):
        self.assertIn('Confirmed', relay.resume(self.github, '456'))
        self.assertIn('already exists', relay.resume(self.github, '456'))
        self.post.assert_called_once()
        self.assertEqual(json.loads(self.post.call_args.kwargs['input']), {
            'ref': 'main', 'inputs': dict(source_run_id='123', date_folder='261202', article_recovery_run_id='456')})

    def test_ocr_wrapper_and_uncertain_dispatch_checked_without_reposting(self):
        self.run.update(path=plans.OCR, conclusion='success', run_attempt=2,
                        display_title='Recover cached OCR pages sources 261202 from Daily 123')
        def timeout(*args, **kwargs):
            self.dispatch()
            raise subprocess.TimeoutExpired('gh', 60)
        self.post.side_effect = timeout
        self.assertIn('Confirmed', relay.resume(self.github, '456'))
        self.post.assert_called_once()

    def test_failed_inline_workflow_with_missing_outputs_uses_its_own_receipt(self):
        self.artifact['workflow_run']['id'] = 123
        self.assertIn('Confirmed', relay.resume(self.github, '123'))

    def test_eight_digit_daily_folder_is_preserved(self):
        self.artifact['name'] = 'recovered-pdf-source-123-20261202-1'
        self.run['display_title'] = 'Recover report articles 20261202 from Daily 123'
        self.receipt['date_folder'] = '20261202'
        self.assertEqual(plans.generation_receipt(self.github, self.run)['date_folder'], '20261202')

    def test_zero_partial_or_already_started_never_dispatch(self):
        self.artifacts.clear()
        relay.resume(self.github, '456')
        self.artifacts.append(self.artifact)
        self.github.raw.return_value = b'tZ   TRANSLATION_COUNT: 0\n'
        relay.resume(self.github, '456')
        self.github.raw.return_value = b'tZ   SELECTED_COUNT: 62\ntZ   TRANSLATION_COUNT: all\n'
        with self.assertRaisesRegex(ValueError, 'selection'):
            relay.resume(self.github, '456')
        self.jobs[0]['conclusion'] = 'success'
        relay.resume(self.github, '456')
        self.post.assert_not_called()

    def test_untrusted_or_mismatched_recovery_rejected(self):
        for obj, changes in ((self.run, dict(head_repository={})), (self.run, dict(head_branch='other')),
                             (self.run, dict(display_title='other')), (self.artifact, dict(expired=True)),
                             (self.artifact, dict(workflow_run={'id': 123})), (self.receipt, dict(date_folder='261201')),
                             (self.receipt, dict(article_receipt_sha256='bad'))):
            with self.subTest(changes=changes), patch.dict(obj, changes), self.assertRaises(ValueError):
                relay.resume(self.github, '456')
        self.post.assert_not_called()

    def test_legacy_delivery_remains_manual_and_requires_success(self):
        self.artifacts.clear()
        self.run.update(conclusion='success')
        self.assertIsNone(plans.generation_receipt(self.github, self.run))
        self.artifact['name'] = 'recovered-wechat-delivery-123-456'
        self.artifacts.append(self.artifact)
        self.receipt.update(complete=True, delivery_complete=True)
        args = (self.github, '456', '123', '261202')
        self.assertEqual(plans.delivery_receipt(*args), self.receipt)
        self.run.update(conclusion='failure')
        with self.assertRaisesRegex(ValueError, 'successful'):
            plans.delivery_receipt(*args)

    def test_new_plan_is_individual_but_existing_five_report_plan_stays_frozen(self):
        key = '_private-workflow-handoff/xhs-recovery/123/261202/' + 'b'*64 + '/articles/shard_0.tar.gz'
        saved_key = '_private-workflow-handoff/xhs/123/261202/article-recovery-456/translation-plan.tar.gz'
        self.enterContext(patch.object(plans, 'GitHub', return_value=self.github))
        keys = self.enterContext(patch.object(plans, 'list_keys', return_value=[key]))
        self.enterContext(patch.object(plans, 'download_directory'))
        self.enterContext(patch.object(plans.shards, 'digest', return_value='c'*64))
        self.enterContext(patch.object(plans, 'validate_articles', return_value=dict(
            source_run_id='123', source_execution_sha='a'*40)))
        create = self.enterContext(patch.object(plans.shards, 'create_plan', side_effect=lambda *a, **kw: dict(
            source_count=61, reports_per_shard=kw['reports_per_shard'] or 1, plan_sha256='temporary')))
        args = (self.github.repository, '123', '456', '261202')
        first = plans.plan_from_delivery(*args)
        self.assertIsNone(create.call_args.kwargs['reports_per_shard'])
        saved = {**first, 'reports_per_shard': 5}
        del saved['plan_sha256']
        saved['plan_sha256'] = hashlib.sha256(json.dumps(saved, sort_keys=True).encode()).hexdigest()
        keys.return_value = [key, saved_key]
        self.enterContext(patch.object(plans.shards, 'load_plan', return_value=saved))
        self.assertEqual(plans.plan_from_delivery(*args), saved)
        saved['source_count'] = 60
        with self.assertRaisesRegex(ValueError, 'replace'):
            plans.plan_from_delivery(*args)


if __name__ == '__main__':
    unittest.main()
