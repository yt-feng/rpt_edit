#!/usr/bin/env python3
"""Real uploader + private handoff regression coverage; all services are local fakes."""
import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import recovered_article_delivery as delivery


class StorageError(RuntimeError):
    def __init__(self, code):
        self.response = {'Error': {'Code': code}}


class Store:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, **kwargs):
        if IfNoneMatch == '*' and Key in self.objects:
            raise StorageError('PreconditionFailed')
        self.objects[Key] = bytes(Body)

    def get_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise StorageError('NoSuchKey')
        return {'Body': io.BytesIO(self.objects[Key])}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)

    def upload_file(self, path, bucket, key, ExtraArgs):
        self.objects[key] = Path(path).read_bytes()
        self.metadata[key] = ExtraArgs['Metadata']

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise StorageError('NoSuchKey')
        return {'ContentLength': len(self.objects[Key]), 'Metadata': self.metadata.get(Key, {})}


def config():
    return delivery.inputs({'SOURCE_RUN_ID': '37854139119', 'SOURCE_HANDOFF_RUN_ID': '37946512807',
        'SOURCE_KIND': 'mineru-recovery', 'DATE_FOLDER': '261008', 'EXPECTED_ARTICLES': '2'})


def original_fixture(attempts=1):
    run = {'id': 37854139119, 'path': delivery.DAILY, 'event': 'schedule', 'head_branch': 'main',
           'repository': {'full_name': 'owner/repo'}, 'head_repository': {'full_name': 'owner/repo'},
           'head_sha': 'a' * 40, 'status': 'completed', 'conclusion': 'failure', 'run_attempt': attempts}
    page = {'total_count': 3, 'jobs': [dict(id=index, name=name, run_id=run['id'], head_sha=run['head_sha'],
        status='completed', conclusion='success' if name == 'select-macro-reports' else 'skipped')
        for index, name in enumerate(('select-macro-reports', 'push-xhs-notes-wechat-drafts',
                                     'push-portal-translated-wechat-drafts'), 1)]}
    return run, [copy.deepcopy(page) for _ in range(attempts)]


def context():
    return {'schema_version': 1, 'source_run_id': '37854139119', 'source_handoff_run_id': '37946512807',
            'source_kind': 'mineru-recovery', 'date_folder': '261008', 'expected_articles': 2,
            'source_execution_sha': 'a' * 40, 'handoff_execution_sha': 'b' * 40,
            'source_receipt_sha256': 'c' * 64, 'manifest_sha256': 'd' * 64}


class PrimaryUploadWaitTests(unittest.TestCase):
    def setUp(self):
        self.config = config()
        self.config['SOURCE_HANDOFF_RUN_ID'] = self.config['SOURCE_RUN_ID']
        self.run, pages = original_fixture()
        self.run.update(status='in_progress', conclusion=None)
        self.page = pages[0]
        self.env = {'GITHUB_ACTIONS': 'true', 'GITHUB_REF': 'refs/heads/main',
                    'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_RUN_ID': self.config['SOURCE_RUN_ID'],
                    'GITHUB_RUN_ATTEMPT': '1', 'GITHUB_SHA': self.run['head_sha'],
                    'GITHUB_WORKFLOW_REF': 'owner/repo/' + delivery.DAILY + '@refs/heads/main'}
        self.now, self.sleeps = 0, []

    def sleep(self, seconds):
        self.now += seconds
        self.sleeps.append(seconds)

    def wait(self, **kwargs):
        return delivery.wait_for_primary_upload(self.config, self.env, timeout=30, poll=10,
            clock=lambda: self.now, sleep=self.sleep, **kwargs)

    def page_with(self, status, conclusion=None):
        page = copy.deepcopy(self.page)
        page['jobs'][1].update(status=status, conclusion=conclusion)
        return page

    def test_same_attempt_waits_through_queued_and_active_before_returning_terminal_job(self):
        with patch.object(delivery, 'api', return_value=self.run) as api, patch.object(delivery, 'jobs', side_effect=[self.page_with('queued'), self.page_with('in_progress'), self.page_with('completed', 'failure')]) as jobs:
            result = self.wait()
        self.assertEqual(result, {'run_id': self.config['SOURCE_RUN_ID'], 'run_attempt': 1, 'job_id': 2})
        self.assertEqual(self.sleeps, [10, 10])
        self.assertEqual(api.call_count, 4)  # Includes the final cancellation readback.
        self.assertTrue(all(call.args == ('owner/repo', self.config['SOURCE_RUN_ID'], 1) for call in jobs.call_args_list))

    def test_missing_publisher_is_pending_and_incomplete_inventory_is_never_admitted(self):
        missing = {'total_count': 0, 'jobs': []}
        with patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', side_effect=[missing, self.page]):
            self.assertEqual(self.wait()['job_id'], 2)
        self.assertEqual(self.sleeps, [10])
        for changed in ({**self.page, 'total_count': 99},
                        {'total_count': 2, 'jobs': [self.page['jobs'][1], self.page['jobs'][1]]}):
            with self.subTest(page=changed), patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', return_value=changed):
                with self.assertRaisesRegex(delivery.DeliveryError, 'primary_wait_jobs_incomplete'):
                    self.wait()

    def test_cancelled_producer_changed_attempt_or_identity_never_passes(self):
        for changes, reason in (({'status': 'completed', 'conclusion': 'cancelled'}, 'producer_cancelled'),
                                ({'run_attempt': 2}, 'producer_identity_changed'),
                                ({'head_sha': 'b' * 40}, 'producer_identity_changed'),
                                ({'head_repository': {'full_name': 'foreign/repo'}}, 'producer_identity_changed')):
            with self.subTest(changes=changes), patch.object(delivery, 'api', return_value={**self.run, **changes}), patch.object(delivery, 'jobs') as jobs:
                with self.assertRaisesRegex(delivery.DeliveryError, 'primary_wait_' + reason):
                    self.wait()
                jobs.assert_not_called()
        cancelled = {**self.run, 'status': 'completed', 'conclusion': 'cancelled'}
        with patch.object(delivery, 'api', side_effect=[self.run, cancelled]), patch.object(delivery, 'jobs', return_value=self.page):
            with self.assertRaisesRegex(delivery.DeliveryError, 'producer_cancelled'):
                self.wait()

    def test_foreign_or_duplicate_publisher_jobs_never_pass(self):
        for mutation in ('run', 'sha', 'attempt', 'duplicate', 'missing-conclusion'):
            page = copy.deepcopy(self.page)
            if mutation == 'run': page['jobs'][1]['run_id'] += 1
            if mutation == 'sha': page['jobs'][1]['head_sha'] = 'b' * 40
            if mutation == 'attempt': page['jobs'][1]['run_attempt'] = 2
            if mutation == 'duplicate':
                page['jobs'].append({**page['jobs'][1], 'id': 4}); page['total_count'] += 1
            if mutation == 'missing-conclusion': page['jobs'][1]['conclusion'] = None
            with self.subTest(mutation=mutation), patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', return_value=page):
                with self.assertRaises(delivery.DeliveryError):
                    self.wait()

    def test_timeout_is_read_only_and_preserves_original_admission(self):
        with patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', return_value=self.page_with('in_progress')), patch.object(delivery, 'prepare') as prepare, patch.object(delivery, 'write_json') as write:
            with self.assertRaisesRegex(delivery.DeliveryError, 'primary_wait_deadline_reached'):
                self.wait()
            prepare.assert_not_called(); write.assert_not_called()
        self.assertEqual(self.now, 30)
        success = self.page_with('completed', 'success')
        with patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', return_value=success):
            self.now = 0
            self.assertEqual(self.wait()['job_id'], 2)
        # Read-only waiting cannot turn a successful/unsupported publisher into
        # permission to create another set of recovered drafts.
        with self.assertRaisesRegex(delivery.DeliveryError, 'original_upload_not_proven_skipped'):
            delivery.validate_original(self.run, [success], self.config, 'owner/repo', self.config['SOURCE_RUN_ID'])

    def test_wait_cli_failure_creates_no_workspace_or_r2_client(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / 'not-created'
            env = {**self.env, **{key: str(value) for key, value in self.config.items()}}
            with patch.dict(delivery.os.environ, env, clear=True), patch.object(delivery, 'wait_for_primary_upload', side_effect=delivery.DeliveryError('primary_wait_deadline_reached')), patch('private_workflow_handoff.build_r2_client') as client, patch.object(delivery, 'prepare') as prepare, redirect_stdout(io.StringIO()) as public:
                self.assertEqual(delivery.main(['wait-primary-upload', '--workspace', str(workspace)]), 2)
            client.assert_not_called(); prepare.assert_not_called()
            self.assertFalse(workspace.exists())
            self.assertIn('primary_wait_deadline_reached', public.getvalue())

    def test_wait_cli_authenticates_current_publisher_without_a_recovery_source_kind(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Path(temporary) / 'not-created'
            env = {**self.env, 'SOURCE_RUN_ID': self.config['SOURCE_RUN_ID'],
                   'SOURCE_HANDOFF_RUN_ID': self.config['SOURCE_RUN_ID'], 'SOURCE_KIND': ''}
            with patch.dict(delivery.os.environ, env, clear=True), patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', return_value=self.page), patch('private_workflow_handoff.build_r2_client') as client, patch.object(delivery, 'prepare') as prepare, redirect_stdout(io.StringIO()):
                self.assertEqual(delivery.main(['wait-primary-upload', '--workspace', str(workspace)]), 0)
                with self.assertRaises(delivery.DeliveryError):
                    delivery.inputs(delivery.os.environ)
            client.assert_not_called(); prepare.assert_not_called()
            self.assertFalse(workspace.exists())

    def test_wait_retries_a_moving_job_inventory_from_current_run_identity(self):
        for category in ('delivery_jobs_changed', 'delivery_jobs_incomplete'):
            self.now, self.sleeps = 0, []
            with self.subTest(category=category), patch.object(delivery, 'api', return_value=self.run) as api, patch.object(delivery, 'jobs', side_effect=[delivery.DeliveryError(category), self.page]) as jobs:
                self.assertEqual(self.wait()['job_id'], 2)
                self.assertEqual(jobs.call_count, 2)
                self.assertEqual(api.call_count, 3)
                self.assertEqual(self.sleeps, [1])
        self.now, self.sleeps = 0, []
        with patch.object(delivery, 'api', side_effect=[delivery.DeliveryError('delivery_github_metadata_failed'), self.run, self.run]) as api, patch.object(delivery, 'jobs', return_value=self.page):
            self.assertEqual(self.wait()['job_id'], 2)
            self.assertEqual(api.call_count, 3)
            self.assertEqual(self.sleeps, [1])

    def test_three_failed_reads_stop_without_workspace_r2_or_admission(self):
        wait = delivery.wait_for_primary_upload
        for category in ('delivery_jobs_changed', 'delivery_jobs_incomplete', 'delivery_github_metadata_failed'):
            self.now, self.sleeps = 0, []
            with self.subTest(category=category), tempfile.TemporaryDirectory() as temporary:
                workspace = Path(temporary) / 'untouched'
                env = {**self.env, **{key: str(value) for key, value in self.config.items()}}
                def bounded(config, env):
                    return wait(config, env, timeout=30, clock=lambda: self.now, sleep=self.sleep)
                with patch.dict(delivery.os.environ, env, clear=True), patch.object(delivery, 'wait_for_primary_upload', side_effect=bounded), patch.object(delivery, 'api', return_value=self.run), patch.object(delivery, 'jobs', side_effect=delivery.DeliveryError(category)) as jobs, patch('private_workflow_handoff.build_r2_client') as client, patch.object(delivery, 'prepare') as prepare, redirect_stdout(io.StringIO()):
                    self.assertEqual(delivery.main(['wait-primary-upload', '--workspace', str(workspace)]), 2)
                self.assertEqual(jobs.call_count, 3)
                self.assertEqual(self.sleeps, [1, 3])
                client.assert_not_called(); prepare.assert_not_called()
                self.assertFalse(workspace.exists())

    def test_wait_is_available_only_to_same_current_daily_producer(self):
        for key, value in (('GITHUB_RUN_ID', '999'), ('GITHUB_RUN_ATTEMPT', '11'),
                           ('GITHUB_WORKFLOW_REF', 'owner/repo/' + delivery.WORKFLOW + '@refs/heads/main')):
            with self.subTest(key=key), patch.dict(self.env, {key: value}), patch.object(delivery, 'api') as api:
                with self.assertRaisesRegex(delivery.DeliveryError, 'requires_current_daily'):
                    self.wait()
                api.assert_not_called()


class ProgressiveRecoveryBridgeTests(unittest.TestCase):
    def setUp(self):
        import progressive_wechat_delivery as progressive
        self.progressive = progressive
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.workspace = Path(self.temporary.name)
        self.context = context()
        sources, groups = [], []
        for index in range(2):
            source_pdf = f'source-{index}.pdf'
            sha = str(index + 1) * 64
            source = {'source_id': progressive.digest((source_pdf + '\0' + sha).encode()),
                      'source_pdf': source_pdf, 'content_sha256': sha, 'selected': True, 'account': None,
                      'staged_name': source_pdf, 'report_relative': f'shard_0/source-{index}'}
            sources.append(source)
            group = {'account': None, 'source_ids': [source['source_id']]}
            groups.append({**group, 'group_id': progressive.digest(progressive.encoded(group))})
        self.plan = {'schema_version': 1, 'source_run_id': self.context['source_run_id'],
                     'source_execution_sha': self.context['source_execution_sha'],
                     'date_folder': self.context['date_folder'], 'manifest_sha256': self.context['manifest_sha256'],
                     'articles_per_draft': 3, 'reports_per_shard': 5, 'selection_limit': 2,
                     'sources': sources, 'groups': groups}
        self.plan['plan_sha256'] = progressive.digest(progressive.encoded(self.plan))
        self.context['progressive_plan_sha256'] = self.plan['plan_sha256']
        delivery.write_json(self.workspace / 'context.json', self.context)
        delivery.write_json(self.workspace / 'checkpoint/progressive_plan.json', self.plan)
        delivery.write_json(self.workspace / 'checkpoint/articles' / delivery.ARTICLE_RECEIPT, {})

    def test_partial_primary_transfer_uses_shared_group_receipts_instead_of_legacy_upload(self):
        import push_xhs_notes_to_wechat_drafts as uploader
        result = {'ok': True, 'delivery_complete': True, 'article_count': 2, 'draft_count': 2,
                  'source_report_count': 2, 'figure_verification_complete': True,
                  'editorial_changes_preserved': True}
        with patch.object(delivery, 'article_receipt'), \
             patch.object(self.progressive, 'resume_from_recovery', return_value=result) as resume, \
             patch.object(self.progressive, 'validate_recovery_delivery', return_value=dict(result)), \
             patch.object(uploader, 'main') as legacy:
            accepted = delivery.upload_wechat(self.workspace, Store(), 'private')
        legacy.assert_not_called()
        resume.assert_called_once()
        self.assertEqual(resume.call_args.args[0], self.plan)
        self.assertEqual(resume.call_args.args[1], self.workspace / 'checkpoint/articles')
        self.assertTrue(accepted['complete'])
        self.assertTrue(accepted['editorial_changes_preserved'])
        self.assertEqual(accepted['source_run_id'], self.context['source_run_id'])
        self.assertEqual(accepted['progressive_plan_sha256'], self.plan['plan_sha256'])

    def test_recovery_sources_must_match_the_plan_before_claiming_or_generating(self):
        changed = copy.deepcopy(self.plan)
        changed['manifest_sha256'] = 'f' * 64
        def authenticate(config_value, env, *, progressive, **kwargs):
            progressive.update(changed)
            return 'a' * 40, 'b' * 40
        with patch.object(delivery, 'authenticated_context', side_effect=authenticate), \
             patch('private_workflow_handoff.download_directory'), \
             patch.object(delivery, 'validate_source', return_value=context()), \
             patch.object(delivery, 'claim_original') as claim:
            with self.assertRaisesRegex(delivery.DeliveryError, 'progressive_manifest_changed'):
                delivery.prepare(self.workspace / 'new', config(), {}, Store(), 'private')
        claim.assert_not_called()
        self.assertFalse((self.workspace / 'new/context.json').exists())

    def test_incomplete_progressive_or_unbound_plan_cannot_publish_complete_recovery(self):
        result = {'ok': True, 'delivery_complete': False, 'source_report_count': 2,
                  'figure_verification_complete': True}
        with patch.object(delivery, 'article_receipt'), \
             patch.object(self.progressive, 'validate_recovery_delivery', return_value=result):
            with self.assertRaisesRegex(delivery.DeliveryError, 'progressive_wechat_delivery_incomplete'):
                delivery.validate_delivery(self.workspace)
        self.assertFalse((self.workspace / 'wechat_delivery_receipt.json').exists())
        changed = copy.deepcopy(self.plan)
        changed['sources'][0]['account'] = 'kc'
        delivery.write_json(self.workspace / 'checkpoint/progressive_plan.json', changed)
        with patch.object(delivery, 'article_receipt'), patch.object(self.progressive, 'resume_from_recovery') as resume:
            with self.assertRaises(ValueError):
                delivery.upload_wechat(self.workspace, Store(), 'private')
        resume.assert_not_called()


class SourceAuthenticationTests(unittest.TestCase):
    def cache_recovery_metadata(self):
        from market_views_publication import OCR_CACHE_RECOVERY_WORKFLOW
        from market_views_source_readiness import SOURCE_KIND_GATES
        config = delivery.inputs({'SOURCE_RUN_ID': '37388263555', 'SOURCE_HANDOFF_RUN_ID': '456',
            'SOURCE_KIND': 'ocr-synthesis', 'DATE_FOLDER': '261005', 'EXPECTED_ARTICLES': '2'})
        original, pages = original_fixture()
        original['id'] = int(config['SOURCE_RUN_ID'])
        for job in pages[0]['jobs']:
            job['run_id'] = original['id']
        handoff = dict(original, id=456, path=OCR_CACHE_RECOVERY_WORKFLOW, head_sha='b' * 40,
                       event='workflow_dispatch', status='in_progress', conclusion=None)
        name, gates = SOURCE_KIND_GATES[(OCR_CACHE_RECOVERY_WORKFLOW, 'ocr-synthesis')]
        handoff_jobs = {'total_count': 1, 'jobs': [dict(id=10, name=name, run_id=456, head_sha='b' * 40,
            status='completed', conclusion='success', steps=[
                dict(name=gate, number=index, status='completed', conclusion='success')
                for index, gate in enumerate(gates, 1)])]}
        env = {'GITHUB_REPOSITORY': 'owner/repo', 'GITHUB_ACTIONS': 'true', 'GITHUB_REF': 'refs/heads/main',
               'GITHUB_WORKFLOW_REF': 'owner/repo/' + OCR_CACHE_RECOVERY_WORKFLOW + '@refs/heads/main',
               'GITHUB_RUN_ID': '456'}
        def api(repository, run):
            assert repository == 'owner/repo'
            return {config['SOURCE_RUN_ID']: original, '456': handoff}[run]
        def jobs(repository, run, attempt=None):
            assert repository == 'owner/repo'
            assert (run, attempt) in {(config['SOURCE_RUN_ID'], 1), ('456', None)}
            return pages[0] if run == config['SOURCE_RUN_ID'] else handoff_jobs
        return config, env, original, handoff, handoff_jobs, api, jobs

    def test_cache_recovery_uses_real_source_validation_and_only_new_private_namespace(self):
        from test_recover_report_articles import ArticleRecoveryTests
        from private_workflow_handoff import upload_directory
        harness = ArticleRecoveryTests()
        harness.setUp()
        self.addCleanup(harness.doCleanups)
        source = harness.ocr(cache_recovery=True).root / 'summaries/261005'
        config, env, original, handoff, handoff_jobs, api, jobs = self.cache_recovery_metadata()
        store = Store()
        key = '_private-workflow-handoff/market-ocr-cache-recovery/456/261005/shard_0.tar.gz'
        with redirect_stdout(io.StringIO()):
            upload_directory(source, key, client=store, bucket='private')
        workspace = harness.root / 'generation'
        with patch.object(delivery, 'api', side_effect=api), patch.object(delivery, 'jobs', side_effect=jobs), \
             redirect_stdout(io.StringIO()):
            actual = delivery.prepare(workspace, config, env, store, 'private')
        self.assertEqual((actual['source_run_id'], actual['source_handoff_run_id']), ('37388263555', '456'))
        self.assertEqual((actual['source_execution_sha'], actual['handoff_execution_sha']), ('a' * 40, 'b' * 40))
        self.assertEqual(actual['source_receipt_sha256'], delivery.digest((source / 'ocr_synthesis_receipt.json').read_bytes()))
        self.assertFalse(any('/market-ocr-synthesis/' in path for path in store.objects))
        self.assertEqual(harness.calls, [])

    def test_distinct_ocr_daily_or_failed_recovery_is_rejected_before_private_download(self):
        config, env, original, handoff, handoff_jobs, api, jobs = self.cache_recovery_metadata()
        baseline = copy.deepcopy(handoff)
        baseline_jobs = copy.deepcopy(handoff_jobs)
        mutations = [('path', delivery.DAILY), ('path', delivery.MANUAL), ('event', 'schedule'),
                     ('head_branch', 'feature'), ('repository', {'full_name': 'other/repo'}),
                     ('head_repository', {'full_name': 'other/repo'})]
        for field, value in mutations:
            handoff.clear(); handoff.update(copy.deepcopy(baseline)); handoff[field] = value
            with self.subTest(field=field, value=value), patch.object(delivery, 'api', side_effect=api), \
                 patch.object(delivery, 'jobs', side_effect=jobs), \
                 patch('private_workflow_handoff.download_directory') as download, self.assertRaises(ValueError):
                delivery.prepare(Path('/unused'), config, env, Store(), 'private')
            download.assert_not_called()
        handoff.clear(); handoff.update(baseline)
        for index in range(2):
            handoff_jobs.clear(); handoff_jobs.update(copy.deepcopy(baseline_jobs))
            handoff_jobs['jobs'][0]['steps'][index]['conclusion'] = 'failure'
            with self.subTest(index=index), patch.object(delivery, 'api', side_effect=api), \
                 patch.object(delivery, 'jobs', side_effect=jobs), \
                 patch('private_workflow_handoff.download_directory') as download, self.assertRaises(ValueError):
                delivery.prepare(Path('/unused'), config, env, Store(), 'private')
            download.assert_not_called()

    def test_historical_original_and_distinct_handoff_identity(self):
        run, pages = original_fixture()
        self.assertEqual(delivery.validate_original(run, pages, config(), 'owner/repo', '999'), 'a' * 40)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'selected_to_process_manifest.json').write_bytes(b'[]')
            import recover_durable_mineru_sources as recovery
            (root / recovery.RECEIPT).write_bytes(b'{}')
            receipt = {'source_run_id': config()['SOURCE_RUN_ID'], 'source_execution_sha': 'a' * 40}
            with patch.object(recovery, 'validate_sources', return_value=receipt) as validate:
                actual = delivery.validate_source(root, config(), 'a' * 40, 'b' * 40)
            self.assertEqual(actual['source_run_id'], '37854139119')
            self.assertEqual(actual['source_handoff_run_id'], '37946512807')
            self.assertEqual(validate.call_args.kwargs,
                {'expected_recovery_run_id': '37946512807', 'expected_execution_sha': 'b' * 40})

    def test_current_daily_does_not_wait_for_future_translated_upload(self):
        run, pages = original_fixture()
        pages[0]['jobs'][-1].update(status='queued', conclusion=None)
        for state in ('in_progress', 'queued', 'pending', 'waiting', 'requested'):
            run['status'] = state
            delivery.validate_original(run, pages, config(), 'owner/repo', str(run['id']))
            with self.assertRaisesRegex(delivery.DeliveryError, 'original_daily_not_complete'):
                delivery.validate_original(run, pages, config(), 'owner/repo', '999')
        pages[0]['jobs'][-1].update(status='in_progress')
        with self.assertRaisesRegex(delivery.DeliveryError, 'already_started'):
            delivery.validate_original(run, pages, config(), 'owner/repo', str(run['id']))

    def test_no_prior_attempt_upload_can_be_hidden_by_latest_skip(self):
        run, pages = original_fixture(2)
        for index in (1, 2):
            for outcome in ('success', 'failure', 'cancelled', None):
                changed = copy.deepcopy(pages)
                changed[0]['jobs'][index]['conclusion'] = outcome
                with self.subTest(index=index, outcome=outcome), self.assertRaises(delivery.DeliveryError):
                    delivery.validate_original(run, changed, config(), 'owner/repo', '999')
        with self.assertRaises(delivery.DeliveryError):
            delivery.validate_original(run, pages[1:], config(), 'owner/repo', '999')

    def progressive_plan(self, config_value=None, **changes):
        value = config_value or config()
        return {'schema_version': 1, 'source_run_id': value['SOURCE_RUN_ID'],
                'date_folder': value['DATE_FOLDER'], 'source_execution_sha': 'a' * 40,
                'sources': [{}, {}], 'manifest_sha256': 'd' * 64, 'plan_sha256': 'e' * 64, **changes}

    def progressive_marker(self):
        return {'name': 'Initialize progressive WeChat delivery plan',
                'status': 'completed', 'conclusion': 'success'}

    def test_only_stopped_progressive_publishers_with_the_original_plan_can_transfer(self):
        run, pages = original_fixture(2)
        for page in pages:
            page['jobs'][1].update(conclusion='failure', steps=[self.progressive_marker()])
        plan = self.progressive_plan()
        self.assertEqual(delivery.validate_original(run, pages, config(), 'owner/repo', '999',
                                                    progressive_plan=plan), 'a' * 40)
        for attempt in (0, 1):
            for field, value in [('status', 'in_progress'), ('conclusion', 'success'), ('steps', []),
                                 ('steps', [dict(self.progressive_marker(), conclusion='failure')])]:
                changed = copy.deepcopy(pages)
                changed[attempt]['jobs'][1][field] = value
                with self.subTest(attempt=attempt, field=field, value=value), self.assertRaises(delivery.DeliveryError):
                    delivery.validate_original(run, changed, config(), 'owner/repo', '999', progressive_plan=plan)
        pages[0]['jobs'][2]['conclusion'] = 'failure'
        with self.assertRaisesRegex(delivery.DeliveryError, 'original_upload_not_proven_skipped'):
            delivery.validate_original(run, pages, config(), 'owner/repo', '999', progressive_plan=plan)

    def test_timed_out_progressive_publisher_requires_original_plan_and_completed_initialize(self):
        run, pages = original_fixture()
        pages[0]['jobs'][1].update(conclusion='timed_out', steps=[self.progressive_marker()])
        plan = self.progressive_plan()
        self.assertEqual(delivery.validate_original(run, pages, config(), 'owner/repo', '999', progressive_plan=plan), 'a' * 40)
        with self.assertRaisesRegex(delivery.DeliveryError, 'original_upload_not_proven_skipped'):
            delivery.validate_original(run, pages, config(), 'owner/repo', '999')
        for steps in ([], [dict(self.progressive_marker(), conclusion='failure')],
                      [dict(self.progressive_marker(), status='in_progress')]):
            pages[0]['jobs'][1]['steps'] = steps
            with self.subTest(steps=steps), self.assertRaisesRegex(delivery.DeliveryError, 'original_upload_not_proven_skipped'):
                delivery.validate_original(run, pages, config(), 'owner/repo', '999', progressive_plan=plan)
        pages[0]['jobs'][1]['steps'] = [self.progressive_marker()]
        with self.assertRaisesRegex(delivery.DeliveryError, 'progressive_original_identity_invalid'):
            delivery.validate_original(run, pages, config(), 'owner/repo', '999', progressive_plan=self.progressive_plan(source_execution_sha='b' * 40))

    def test_progressive_transfer_rejects_different_batch_commit_run_or_count(self):
        run, pages = original_fixture()
        pages[0]['jobs'][1].update(conclusion='cancelled', steps=[self.progressive_marker()])
        for field, value in [('source_run_id', '999'), ('date_folder', '261009'),
                             ('source_execution_sha', 'b' * 40), ('sources', [{}]), ('plan_sha256', 'bad')]:
            with self.subTest(field=field), self.assertRaisesRegex(delivery.DeliveryError, 'progressive_original_identity'):
                delivery.validate_original(run, pages, config(), 'owner/repo', '999',
                                           progressive_plan=self.progressive_plan(**{field: value}))

    def test_skipped_final_upload_still_discovers_earlier_progressive_groups(self):
        config_value, env, original, handoff, handoff_jobs, api, jobs = self.cache_recovery_metadata()
        plan = self.progressive_plan(config_value)
        discovered = {}
        with patch.object(delivery, 'api', side_effect=api), patch.object(delivery, 'jobs', side_effect=jobs), \
             patch.object(delivery, 'optional_progressive_plan', return_value=plan) as inspect:
            result = delivery.authenticated_context(config_value, env, client=Store(), bucket='private', progressive=discovered)
        self.assertEqual(result, ('a' * 40, 'b' * 40))
        self.assertEqual(discovered, plan)
        inspect.assert_called_once()

    def test_source_gate_readback_can_settle_after_the_producer_starts_delivery(self):
        config, env, _, _, handoff_jobs, api, jobs = self.cache_recovery_metadata()
        pending = copy.deepcopy(handoff_jobs)
        pending['jobs'][0]['steps'][-1].update(status='in_progress', conclusion=None)
        original_jobs = jobs('owner/repo', config['SOURCE_RUN_ID'], 1)
        with patch.object(delivery, 'api', side_effect=api), patch.object(
                delivery, 'jobs', side_effect=[original_jobs, pending, handoff_jobs]) as read, patch.object(
                delivery.time, 'sleep') as wait:
            self.assertEqual(delivery.authenticated_context(config, env), ('a' * 40, 'b' * 40))
        wait.assert_called_once_with(3)
        self.assertEqual(read.call_count, 3)

    def test_source_commit_mismatch_fails_without_retry(self):
        config, env, _, _, handoff_jobs, api, jobs = self.cache_recovery_metadata()
        handoff_jobs['jobs'][0]['head_sha'] = 'c' * 40
        with patch.object(delivery, 'api', side_effect=api), patch.object(delivery, 'jobs', side_effect=jobs), \
                patch.object(delivery.time, 'sleep') as wait:
            with self.assertRaisesRegex(delivery.DeliveryError, 'source_job_run_or_sha_mismatch'):
                delivery.authenticated_context(config, env)
        wait.assert_not_called()

    def test_missing_or_unreadable_progressive_state_never_authorizes_legacy_failed_upload(self):
        store = Store()
        self.assertIsNone(delivery.optional_progressive_plan(store, 'private', config(), 'a' * 40))
        with patch.object(store, 'head_object', side_effect=StorageError('AccessDenied')):
            with self.assertRaisesRegex(delivery.DeliveryError, 'progressive_plan_unavailable'):
                delivery.optional_progressive_plan(store, 'private', config(), 'a' * 40)
        run, pages = original_fixture()
        pages[0]['jobs'][1].update(conclusion='failure')
        with self.assertRaisesRegex(delivery.DeliveryError, 'original_upload_not_proven_skipped'):
            delivery.validate_original(run, pages, config(), 'owner/repo', '999', progressive_plan=self.progressive_plan())

    def test_invalid_repository_or_source_does_not_call_services(self):
        run, pages = original_fixture()
        for field, value in (('head_branch', 'other'), ('path', delivery.MANUAL), ('head_sha', 'x'),
                             ('repository', {'full_name': 'other/repo'})):
            with self.subTest(field=field), self.assertRaises(delivery.DeliveryError):
                delivery.validate_original(dict(run, **{field: value}), pages, config(), 'owner/repo', '999')
        with patch('requests.get') as command:
            with self.assertRaises(delivery.DeliveryError):
                delivery.api('owner/repo/escape', '1')
            command.assert_not_called()

    def test_same_manifest_cannot_be_delivered_by_two_original_runs(self):
        store, value = Store(), context()
        delivery.claim_original(value, store, 'private')
        delivery.claim_original(value, store, 'private')
        with self.assertRaisesRegex(delivery.DeliveryError, 'other_original_run'):
            delivery.claim_original(dict(value, source_run_id='37232504334'), store, 'private')

    def test_only_absence_can_skip_checkpoint_restore(self):
        store = Store()
        self.assertFalse(delivery.optional_download('x', Path('/unused'), store, 'private'))
        with patch.object(store, 'head_object', side_effect=StorageError('AccessDenied')):
            with self.assertRaisesRegex(delivery.DeliveryError, 'checkpoint_unavailable'):
                delivery.optional_download('x', Path('/unused'), store, 'private')


class MetadataResponse:
    def __init__(self, body=b'{"id":123}', *, status=200, headers=None, chunks=None):
        self.status_code = status
        self.headers = headers or {}
        self.chunks = [body] if chunks is None else chunks
        self.closed = False
        self.read = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def iter_content(self, *, chunk_size):
        assert chunk_size == 64 * 1024
        self.read = True
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            yield chunk


class MetadataApiTests(unittest.TestCase):
    def test_authenticated_fixed_host_requests_work_without_any_cli(self):
        for suffix in ('123', '123/jobs?per_page=100&page=10&filter=latest',
                       '123/attempts/10/jobs?per_page=100&page=1'):
            response = MetadataResponse()
            with self.subTest(suffix=suffix), patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), \
                 patch('requests.get', return_value=response) as get, \
                 patch('subprocess.run', side_effect=FileNotFoundError('gh')) as command:
                self.assertEqual(delivery.api('owner/repo', suffix), {'id': 123})
                command.assert_not_called()
                get.assert_called_once_with('https://api.github.com/repos/owner/repo/actions/runs/' + suffix,
                    headers={'Authorization': 'Bearer PRIVATE_TOKEN', 'Accept': 'application/vnd.github+json',
                             'X-GitHub-Api-Version': '2022-11-28'},
                    timeout=45, allow_redirects=False, stream=True)
                self.assertTrue(response.closed)

    def test_invalid_coordinates_and_absent_auth_never_send_a_request(self):
        with patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), patch('requests.get') as get:
            for repository in ('../repo', 'owner/..', 'owner/repo/escape', 'owner/repo?token=secret',
                               'owner@host/repo', 'https://example.com/owner/repo'):
                with self.subTest(repository=repository), self.assertRaisesRegex(delivery.DeliveryError, '^invalid_delivery_repository$'):
                    delivery.api(repository, '123')
            for suffix in ('../secrets', '123/../../secrets', '123?token=secret', '123#fragment',
                           '123/jobs?per_page=100&page=11&filter=latest',
                           '123/attempts/0/jobs?per_page=100&page=1', 'https://example.com/'):
                with self.subTest(suffix=suffix), self.assertRaisesRegex(delivery.DeliveryError, '^invalid_delivery_metadata_path$'):
                    delivery.api('owner/repo', suffix)
            for token in ('', ' PRIVATE_TOKEN', 'PRIVATE_TOKEN\n', 'PRIVATE\rTOKEN'):
                with patch.dict(delivery.os.environ, {'GH_TOKEN': token}), \
                     self.assertRaisesRegex(delivery.DeliveryError, '^delivery_github_token_missing_or_invalid$'):
                    delivery.api('owner/repo', '123')
            get.assert_not_called()

    def test_non_success_and_redirects_are_closed_without_reading_private_bodies(self):
        for status in (301, 302, 307, 401, 403, 404, 500):
            response = MetadataResponse(b'PRIVATE_BODY PRIVATE_TOKEN', status=status,
                                        headers={'Location': 'https://untrusted.example/'})
            with self.subTest(status=status), patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), \
                 patch('requests.get', return_value=response), \
                 self.assertRaisesRegex(delivery.DeliveryError, '^delivery_github_metadata_failed$'):
                delivery.api('owner/repo', '123')
            self.assertTrue(response.closed)
            self.assertFalse(response.read)

    def test_metadata_has_both_declared_and_streamed_size_limits(self):
        limit = 16 * 1024 * 1024
        for response in (MetadataResponse(headers={'Content-Length': str(limit + 1)}),
                         MetadataResponse(headers={'Content-Length': '10'},
                                          chunks=[b' ' * (64 * 1024)] * 256 + [b'x'])):
            with patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), \
                 patch('requests.get', return_value=response), \
                 self.assertRaisesRegex(delivery.DeliveryError, '^delivery_github_metadata_oversized$'):
                delivery.api('owner/repo', '123')
            self.assertTrue(response.closed)
        self.assertTrue(response.read)

    def test_invalid_json_or_headers_never_expose_server_text(self):
        for response in (MetadataResponse(b'PRIVATE_BODY PRIVATE_TOKEN'), MetadataResponse(b'[]'),
                         MetadataResponse(b'\xff'), MetadataResponse(headers={'Content-Length': 'PRIVATE_BODY'})):
            with patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), \
                 patch('requests.get', return_value=response), \
                 self.assertRaisesRegex(delivery.DeliveryError, '^delivery_github_metadata_invalid$'):
                delivery.api('owner/repo', '123')
            self.assertTrue(response.closed)

    def test_transport_and_stream_errors_have_only_fixed_public_categories(self):
        import requests
        import traceback
        for at_request in (True, False):
            error = requests.Timeout('PRIVATE_TOKEN PRIVATE_BODY')
            response = MetadataResponse(chunks=[b'{', error])
            kwargs = {'side_effect': error} if at_request else {'return_value': response}
            with patch.dict(delivery.os.environ, {'GH_TOKEN': 'PRIVATE_TOKEN'}), patch('requests.get', **kwargs):
                try:
                    delivery.api('owner/repo', '123')
                except delivery.DeliveryError as caught:
                    self.assertEqual(str(caught), 'delivery_github_metadata_failed')
                    rendered = ''.join(traceback.format_exception(caught))
                    self.assertNotIn('PRIVATE_TOKEN', rendered)
                    self.assertNotIn('PRIVATE_BODY', rendered)
                else:
                    self.fail('Transport failure was accepted')
            if not at_request:
                self.assertTrue(response.closed)


class IntentTests(unittest.TestCase):
    def setUp(self):
        import push_portal_translated_to_wechat_drafts as api_module
        self.api = api_module
        self.store = Store()
        self.articles = [{'title': 'Fixture', 'author': 'KC', 'content': '<p>Fixture body</p>'}]

    def add(self, articles=None):
        return delivery.guarded_add_draft(self.store, 'private', 'scope', None, 'TEST_TOKEN',
                                         articles or self.articles, 10)

    def test_excluded_payload_creates_no_storage_intent_or_wechat_draft(self):
        with patch.object(self.api, 'post_wechat_json') as post:
            with self.assertRaisesRegex(delivery.DeliveryError, 'jefferies_report'):
                self.add([{'title': 'Neutral', 'content': '<p>来自杰富瑞的调查</p>'}])
            post.assert_not_called()
        self.assertFalse(self.store.objects)

    def test_accepted_intent_reuses_id_after_ack_before_checkpoint_interruption(self):
        with patch.object(self.api, 'post_wechat_json', return_value=object()) as post, \
             patch.object(self.api, 'parse_wechat_json', return_value={'media_id': 'ACK'}):
            self.assertEqual(self.add(), 'ACK')
            self.assertEqual(self.add(), 'ACK')
            post.assert_called_once()
            self.assertEqual(post.call_args.kwargs, {'max_attempts': 1})

    def test_lost_ack_never_performs_second_post(self):
        with patch.object(self.api, 'post_wechat_json', side_effect=self.api.WeChatError('request failed')) as post, \
             patch.object(self.api, 'recover_draft_after_ambiguous_add', return_value=''):
            for _ in range(2):
                with self.assertRaisesRegex(delivery.DeliveryError, 'intent_unresolved'):
                    self.add()
            post.assert_called_once()
        with patch.object(self.api, 'post_wechat_json') as post, \
             patch.object(self.api, 'recover_draft_after_ambiguous_add', return_value='FOUND'):
            self.assertEqual(self.add(), 'FOUND')
            post.assert_not_called()

    def test_definitive_crop_and_size_errors_release_only_rejected_intent(self):
        for code in (53401, 53402, 45008):
            self.store = Store()
            with self.subTest(code=code), patch.object(self.api, 'post_wechat_json', return_value=object()), \
                 patch.object(self.api, 'parse_wechat_json', side_effect=[
                     self.api.WeChatError('known rejection', errcode=code), {'media_id': 'REPAIRED'}]):
                with self.assertRaises(self.api.WeChatError):
                    self.add()
                self.assertEqual(self.store.objects, {})
                self.assertEqual(self.add(), 'REPAIRED')

    def test_unclassified_structured_error_is_not_automatically_released(self):
        with patch.object(self.api, 'post_wechat_json', return_value=object()), \
             patch.object(self.api, 'parse_wechat_json', side_effect=self.api.WeChatError('unknown', errcode=99999)):
            with self.assertRaises(self.api.WeChatError):
                self.add()
        self.assertEqual(len(self.store.objects), 1)

    def test_public_and_materialized_payload_group_identity_is_identical(self):
        public = [{'title': 'Fixture', 'author': 'KC', 'content':
                   '<p>Body</p><a href="https://portal.example.invalid/blog/">Archive</a>'}]
        materialized = self.api.materialize_private_article_payload(public, 'https://private.example.invalid')
        self.assertEqual(self.api.draft_group_key(public), self.api.draft_group_key(materialized))

    def test_real_uploader_cover_fallback_uses_guarded_retry(self):
        from test_wechat_api_verification import WeChatUploaderRecoveryTests
        import push_xhs_notes_to_wechat_drafts as uploader
        harness = WeChatUploaderRecoveryTests()
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()), \
             patch.object(self.api, 'post_wechat_json', return_value=object()) as post, \
             patch.object(self.api, 'parse_wechat_json', side_effect=[
                 self.api.WeChatError('crop rejected', errcode=53401), {'media_id': 'SAFE'}]), \
             patch.object(uploader, 'replacement_cover_media_id', return_value='SAFE_THUMB'):
            harness.run_uploader(uploader, Path(temporary), verification=Mock(return_value={'ok': True}),
                add=lambda session, token, articles, timeout: delivery.guarded_add_draft(
                    self.store, 'private', 'scope', session, token, articles, timeout),
                lookup=Mock(return_value=''), publish=Mock(return_value='PUBLISHED'))
            self.assertEqual(post.call_count, 2)

    def test_real_uploader_split_keeps_first_child_and_resumes_second(self):
        from test_wechat_api_verification import WeChatUploaderRecoveryTests
        import push_xhs_notes_to_wechat_drafts as uploader
        harness = WeChatUploaderRecoveryTests()
        wrapped = lambda session, token, articles, timeout: delivery.guarded_add_draft(
            self.store, 'private', 'scope', session, token, articles, timeout)
        with tempfile.TemporaryDirectory() as temporary, redirect_stdout(io.StringIO()), \
             patch.object(self.api, 'post_wechat_json', return_value=object()) as post, \
             patch.object(self.api, 'parse_wechat_json', side_effect=[
                 self.api.WeChatError('article size out of limit', errcode=45008),
                 {'media_id': 'CHILD1'}, {'media_id': 'CHILD2'}]):
            root = Path(temporary)
            with self.assertRaises(self.api.WeChatError):
                harness.run_uploader(uploader, root, verification=Mock(return_value={'ok': False}), add=wrapped,
                    lookup=Mock(return_value=''), publish=Mock(), article_count=2)
            self.assertEqual(post.call_count, 2)
            harness.run_uploader(uploader, root, verification=Mock(return_value={'ok': True}), add=wrapped,
                lookup=Mock(return_value=''), publish=Mock(return_value='PUBLISHED'), article_count=2)
            self.assertEqual(post.call_count, 3)
            self.assertEqual(len(post.call_args.args[2]['articles']), 1)


class DeliveryWorkflowTests(unittest.TestCase):
    def test_manual_drafts_only_keeps_receipts_and_skips_publication_and_pdf_relay(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = yaml.safe_load(path.read_text())
        events = workflow.get('on', workflow.get(True))
        flag = events['workflow_dispatch']['inputs']['drafts_only']
        self.assertEqual(flag['type'], 'boolean')
        self.assertIs(flag['default'], False)
        self.assertNotIn('drafts_only', events['workflow_call']['inputs'])
        jobs = workflow['jobs']
        generate = jobs['generate']['steps']
        self.assertEqual([step['name'] for step in generate if 'drafts_only' in step.get('if', '')], [
            'Stage only the verified source identity outside the private workspace',
            'Preserve verified PDF source identity before independent article delivery',
        ])
        for step in generate[-2:]:
            self.assertEqual(step['if'], "steps.complete.outcome == 'success' && !inputs.drafts_only")
        self.assertNotIn('drafts_only', jobs['deliver']['if'])
        delivery = jobs['deliver']['steps']
        receipt = next(i for i, step in enumerate(delivery) if step.get('name') == 'Archive verified WeChat delivery counts')
        for step in delivery[:receipt + 1]:
            self.assertNotIn('drafts_only', step.get('if', ''))
        for step in delivery[receipt + 1:]:
            self.assertEqual(step['if'], "inputs.frozen_generation_attempt == '' && !inputs.drafts_only")

    def test_draft_repairs_skip_only_their_own_publication_consumers(self):
        import yaml
        root = Path(__file__).resolve().parents[1] / '.github/workflows'
        source = yaml.safe_load((root / 'recover-report-article-delivery.yml').read_text())
        self.assertEqual(source['run-name'], 'Batch recovery ${{ inputs.date_folder }} from '
                         "${{ inputs.source_run_id }}${{ inputs.drafts_only && ' [partial]' || '' }}")
        for filename, job in [('queue-reconciliation.yml', 'distribute'),
                              ('portal-extended-locales-source.yml', 'capture')]:
            config = yaml.safe_load((root / filename).read_text())
            condition = ' '.join(config['jobs'][job]['if'].split())
            self.assertIn("(github.event.workflow_run.path != '.github/workflows/recover-report-article-delivery.yml' || "
                          "(!endsWith(github.event.workflow_run.display_title, ' [partial]') && "
                          "!endsWith(github.event.workflow_run.display_title, ' [drafts only]'))) &&", condition)

    def test_website_publish_wait_runs_on_hosted_runner_after_successful_delivery(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = path.read_text()
        deliver, publish = workflow.split('\n  deliver:\n', 1)[1].split('\n  await_release:\n', 1)
        jobs = yaml.safe_load(workflow)['jobs']
        wait, verify = jobs['await_release'], jobs['publish']
        self.assertEqual(verify['needs'], ['deliver', 'await_release'])
        self.assertIn("needs.await_release.result == 'success'", verify['if'])
        self.assertEqual(wait['steps'], verify['steps'])
        self.assertIn('--phase "$PUBLICATION_PHASE"', publish)
        for job, phase, permission in [(wait, 'wait', 'write'), (verify, 'verify', 'read')]:
            self.assertEqual(job['env']['PUBLICATION_PHASE'], phase)
            self.assertEqual(job['permissions'], {'actions': permission, 'contents': 'read'})
            self.assertEqual(job['runs-on'], 'ubuntu-latest')
            self.assertEqual(job['timeout-minutes'], 360)
            self.assertIn("!inputs.drafts_only", job['if'])
            self.assertIn("inputs.frozen_generation_attempt == ''", job['if'])
            self.assertNotIn('always()', job['if'])
            self.assertEqual(job['steps'][-1]['with']['if-no-files-found'], 'error')
        self.assertIn('runs-on: [self-hosted, wechat-draft]', deliver)
        self.assertNotRegex(deliver, r'\bgh\s+(?:api|workflow|run)\b')
        self.assertIn('validate-delivery --workspace', deliver)
        self.assertIn('bash scripts/commit_output_dir.sh portal_suite/data/blog_archive', deliver)
        self.assertIn('needs: [deliver]', publish)
        self.assertIn("if: ${{ inputs.upload_wechat && needs.deliver.result == 'success' && inputs.frozen_generation_attempt == '' && !inputs.drafts_only }}", publish)
        self.assertIn('runs-on: ubuntu-latest', publish)
        self.assertNotIn('always()', publish.split('    steps:', 1)[0])
        self.assertIn('GH_TOKEN: ${{ github.token }}', publish)
        self.assertIn('watch_recovered_article_publication.py watch', publish)
        self.assertIn('timeout-minutes: 360', publish)
        self.assertIn('Locate a previous publication attempt without redispatching', publish)
        self.assertIn('artifact-ids: ${{ steps.prior.outputs.id }}', publish)
        self.assertIn('if: ${{ always() }}', publish.split('Preserve publication state', 1)[1])
        self.assertLess(publish.index('artifact-ids:'), publish.index('watch_recovered_article_publication.py watch'))
        self.assertNotIn('gh run list', publish)

    def test_workspace_uses_runner_environment_after_job_starts_not_job_expression_context(self):
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = path.read_text()
        for job_name, prefix, consumer in (
                ('generate', 'recovered-report-articles', 'Authenticate original upload'),
                ('deliver', 'recovered-report-article-delivery', 'Restore complete articles')):
            block = workflow.split('\n  ' + job_name + ':\n', 1)[1].split('\n  deliver:\n', 1)[0]
            job_configuration, steps = block.split('    steps:\n', 1)
            self.assertNotRegex(job_configuration, r'\$\{\{\s*runner\.')
            initialization = steps.split('\n      - ', 1)[0]
            self.assertIn('Initialize isolated article', initialization)
            self.assertIn(f'DELIVERY_WORKSPACE=$RUNNER_TEMP/{prefix}-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT', initialization)
            self.assertIn('>> "$GITHUB_ENV"', initialization)
            self.assertLess(steps.index('Initialize isolated article'), steps.index(consumer))

    def test_generation_timeout_leaves_budget_for_always_saved_checkpoint(self):
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = path.read_text()
        job = workflow.split('\n  generate:\n', 1)[1].split('\n  deliver:\n', 1)[0]
        generate = job.split('- name: Generate only missing bound report articles\n', 1)[1].split('\n      - ', 1)[0]
        pattern = r'timeout-minutes: \$\{\{ inputs.wait_for_primary_upload && (\d+) \|\| (\d+) \}\}'
        waiting_job, direct_job = map(int, re.search(pattern, job).groups())
        waiting_step, direct_step = map(int, re.search(pattern, generate).groups())
        self.assertEqual((waiting_job, waiting_step), (360, 120))
        self.assertGreaterEqual(waiting_job - 180 - waiting_step, 60)
        self.assertEqual(direct_step, 240)
        self.assertGreaterEqual(direct_job - direct_step, 60)
        self.assertLessEqual(direct_job, 360)
        checkpoint = job.split('- name: Save generation progress even after interruption\n', 1)[1].split('\n      - ', 1)[0]
        self.assertIn("always() && steps.prepare.outcome == 'success'", checkpoint)
        self.assertIn('recovered_article_delivery.py save-generation', checkpoint)
        self.assertLess(job.index('Generate only missing bound report articles'), job.index('Save generation progress'))

    def test_primary_wait_precedes_unmodified_recovery_admission_only_when_requested(self):
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = path.read_text()
        call = workflow.split('  workflow_call:', 1)[1].split('permissions:', 1)[0]
        option = call.split('      wait_for_primary_upload:', 1)[1].split('      source_run_id:', 1)[0]
        self.assertIn('type: boolean', option)
        self.assertIn('default: false', option)
        generate = workflow.split('\n  generate:\n', 1)[1].split('\n  deliver:\n', 1)[0]
        wait = generate.split('      - name: Wait for the original Daily publisher to finish', 1)[1].split('      - name:', 1)[0]
        self.assertIn('if: ${{ inputs.wait_for_primary_upload }}', wait)
        self.assertIn('wait-primary-upload --workspace', wait)
        self.assertNotIn('continue-on-error:', wait)
        self.assertLess(generate.index('wait-primary-upload --workspace'), generate.index('prepare --workspace'))
        self.assertLess(generate.index('prepare --workspace'), generate.index('Generate only missing bound report articles'))
        self.assertIn('timeout-minutes: 181', wait)

    def test_successful_primary_route_reuses_sources_without_regeneration_or_another_upload(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = yaml.safe_load(path.read_text())
        generate = workflow['jobs']['generate']
        steps = generate['steps']
        names = [step.get('name') for step in steps]
        wait_index = names.index('Wait for the original Daily publisher to finish')
        download_index = names.index('Download the original Daily selection manifest for source reuse')
        reuse_index = names.index('Reuse verified primary article sources after successful delivery')
        self.assertLess(wait_index, download_index)
        self.assertLess(download_index, reuse_index)
        download = steps[download_index]
        self.assertEqual(download['with']['name'], 'selected-macro-manifest-${{ inputs.source_run_id }}')
        self.assertEqual(download['if'], '${{ inputs.wait_for_primary_upload }}')
        reuse = steps[reuse_index]
        self.assertEqual(reuse['id'], 'reuse')
        self.assertEqual(reuse['if'], '${{ inputs.wait_for_primary_upload }}')
        self.assertIn('reuse_completed_progressive_sources.py', reuse['run'])
        self.assertIn('--manifest _selected_macro_manifest/selected_to_process_manifest.json', reuse['run'])
        self.assertNotIn('continue-on-error', reuse)
        for key in ('article_handoff_prefix', 'article_count', 'manifest_sha256'):
            self.assertEqual(generate['outputs'][key], '${{ steps.frozen.outputs.' + key + ' || steps.reuse.outputs.' + key + ' || steps.complete.outputs.' + key + ' }}')
        self.assertEqual(generate['outputs']['primary_reused'], '${{ steps.reuse.outputs.reuse }}')
        for name in ('Authenticate original upload and restore exact recovery sources',
                     'Generate only missing bound report articles'):
            self.assertEqual(steps[names.index(name)]['if'], "${{ steps.reuse.outputs.reuse != 'true' && inputs.frozen_generation_attempt == '' }}")
        complete = next(step for step in steps if step.get('id') == 'complete')
        self.assertEqual(complete['if'], "${{ steps.reuse.outputs.reuse != 'true' && inputs.frozen_generation_attempt == '' }}")
        checkpoint = steps[names.index('Save generation progress even after interruption')]
        self.assertIn("steps.prepare.outcome == 'success'", checkpoint['if'])
        self.assertIn("needs.generate.outputs.primary_reused != 'true'", workflow['jobs']['deliver']['if'])
        self.assertIn("needs.deliver.result == 'success'", workflow['jobs']['publish']['if'])
        routing_guard = steps[names.index('Require an explicit recovery source route')]
        self.assertEqual(routing_guard['env']['REUSE_PRIMARY'], '${{ steps.reuse.outputs.reuse }}')
        self.assertIn('test "$REUSE_PRIMARY" = true || test "$REUSE_PRIMARY" = false', routing_guard['run'])
        marker = steps[names.index('Verify completed primary source reuse')]
        self.assertEqual(marker['if'], "${{ steps.reuse.outputs.reuse == 'true' }}")
        self.assertIn('test "$ARTICLE_COUNT" = "$EXPECTED_ARTICLES"', marker['run'])
        self.assertLess(names.index('Require an explicit recovery source route'), names.index('Verify completed primary source reuse'))
        events = workflow.get('on', workflow.get(True))
        self.assertEqual(events['workflow_call']['outputs']['primary_reused']['value'], '${{ jobs.generate.outputs.primary_reused }}')

    def test_missing_recovery_sources_block_regeneration_but_not_verified_primary_reuse(self):
        import yaml
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        workflow = yaml.safe_load(path.read_text())
        events = workflow.get('on', workflow.get(True))
        for trigger in ('workflow_call', 'workflow_dispatch'):
            option = events[trigger]['inputs']['recovery_sources_ready']
            self.assertIs(option['default'], True)
            self.assertEqual(option['type'], 'boolean')
        steps = workflow['jobs']['generate']['steps']
        names = [step.get('name') for step in steps]
        guard = steps[names.index('Require verified recovery sources before regeneration')]
        self.assertEqual(guard['if'], "${{ steps.reuse.outputs.reuse != 'true' && inputs.frozen_generation_attempt == '' }}")
        self.assertEqual(guard['env']['RECOVERY_SOURCES_READY'], '${{ inputs.recovery_sources_ready }}')
        self.assertLess(names.index('Verify completed primary source reuse'), names.index(guard['name']))
        self.assertLess(names.index(guard['name']), names.index('Authenticate original upload and restore exact recovery sources'))
        for ready in ('true', 'false', ''):
            result = subprocess.run(['bash', '-e', '-c', guard['run']],
                                    env={**os.environ, 'RECOVERY_SOURCES_READY': ready}, capture_output=True)
            self.assertEqual(result.returncode == 0, ready == 'true')
        self.assertNotIn('continue-on-error', guard)
        self.assertNotIn('SOURCE_KIND', steps[names.index('Reuse verified primary article sources after successful delivery')]['run'])

    def test_workflow_exposes_complete_retained_shards_and_is_draft_only(self):
        path = Path(__file__).resolve().parents[1] / '.github/workflows/recover-report-article-delivery.yml'
        text = path.read_text()
        for required in ('workflow_dispatch:', 'workflow_call:', 'article_handoff_prefix:', 'article_count:',
                         'inputs.upload_wechat', 'secrets.DEEPSEEK_REPORT_NOTES_API_KEY',
                         '--source-handoff-run-id "$SOURCE_HANDOFF_RUN_ID"',
                         '$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT', 'watch_recovered_article_publication.py watch',
                         "always() && steps.prepare.outcome == 'success'", "always() && steps.restore.outcome == 'success'"):
            self.assertIn(required, text)
        self.assertNotIn('delete-prefix', text)
        self.assertNotIn('--publish', text)
        # Public publication requests contain only identities/digests. Original
        # sources, article bodies and draft receipts remain in private storage.
        for upload in text.split('uses: actions/upload-artifact@v4')[1:]:
            block = upload.split('\n      - ', 1)[0]
            self.assertRegex(block, r'path: .*\b(?:pdf-source|recovered-publication-request|publication-state|recovered-wechat-delivery)\.json')
            self.assertNotIn('DELIVERY_WORKSPACE', block)
        self.assertLess(text.index('validate-delivery --workspace'), text.index('Update and commit'))

    def test_main_exposes_fixed_category_and_never_provider_text(self):
        with tempfile.TemporaryDirectory() as temporary:
            env = {**{key: str(value) for key, value in config().items()}, 'GH_TOKEN': 'PRIVATE_TOKEN'}
            with patch.dict(delivery.os.environ, env, clear=True), \
                 patch('private_workflow_handoff.build_r2_client', return_value=Store()), \
                 patch('private_workflow_handoff.r2_bucket', return_value='private'), \
                 patch.object(delivery, 'prepare', side_effect=delivery.DeliveryError('original_upload_not_proven_skipped')), \
                 redirect_stdout(io.StringIO()) as public:
                self.assertEqual(delivery.main(['prepare', '--workspace', temporary]), 2)
                self.assertIn('original_upload_not_proven_skipped', public.getvalue())
                self.assertNotIn('PRIVATE_TOKEN', public.getvalue())
            with patch.dict(delivery.os.environ, env, clear=True), \
                 patch('private_workflow_handoff.build_r2_client', side_effect=RuntimeError('PRIVATE_BODY')), \
                 redirect_stdout(io.StringIO()) as public:
                self.assertEqual(delivery.main(['prepare', '--workspace', temporary]), 2)
                self.assertNotIn('PRIVATE_BODY', public.getvalue())
                self.assertIn('RuntimeError', public.getvalue())


class PrivateRoundTripTests(unittest.TestCase):
    def setUp(self):
        from test_recover_report_articles import ArticleRecoveryTests
        self.harness = ArticleRecoveryTests()
        self.harness.setUp()
        self.addCleanup(self.harness.doCleanups)
        self.source = self.harness.mineru()
        self.config = {'SOURCE_RUN_ID': '123', 'SOURCE_HANDOFF_RUN_ID': '456',
                       'SOURCE_KIND': 'mineru-recovery', 'DATE_FOLDER': '261003', 'EXPECTED_ARTICLES': 7}
        self.context = delivery.validate_source(self.source.output, self.config, 'a' * 40, 'b' * 40)
        self.workspace = self.harness.root / 'generation'
        delivery.write_json(self.workspace / 'context.json', self.context)
        delivery.write_json(self.workspace / 'checkpoint/context.json', self.context)
        with self.harness.paid():
            self.receipt = self.harness.recover(self.source, output=self.workspace / 'checkpoint/articles',
                source_run_id='123', source_execution_sha='a' * 40,
                source_handoff_run_id='456', source_handoff_execution_sha='b' * 40)
        self.store = Store()

    def add_policy_fixture(self, count, *, root=None, generation_failure=False):
        import recover_report_articles as articles
        from wechat_editorial_binding import bind_generated_article, FIELD
        root = root or self.workspace / 'checkpoint/articles'
        receipt = articles.read_json(root / articles.RECEIPT)
        for row in receipt['reports'][:count]:
            directory = root / row['directory']
            status = articles.read_json(directory / 'status.json')
            title = '野村：行业技术与相关数据观察'
            body = '# ' + title + '\n\n自建样本的企业交付数据保持稳定。\n'
            if generation_failure:
                body += '\nInsufficient Balance\n'
            (directory / 'wechat_article.md').write_text(body)
            status['wechat_title'] = title
            status['wechat_title_decision'].update(final_title_after_wording_guard=title,
                neutralization_changes=['neutralized:china_systemic_topic'])
            self.assertTrue(bind_generated_article(directory, status))
            articles.write_json(directory / 'status.json', status)
            row.update(article_sha256=status[FIELD]['article_sha256'], editorial_binding=status[FIELD])
        receipt['files'] = articles.inventory(root, exclude=(articles.RECEIPT,))
        articles.write_json(root / articles.RECEIPT, receipt)
        self.assertEqual(articles.validate_articles(root, 7, '261003'), receipt)
        return receipt

    def run_policy_fixture(self, count):
        from contextlib import ExitStack
        import push_xhs_notes_to_wechat_drafts as uploader
        import push_portal_translated_to_wechat_drafts as api_module
        self.add_policy_fixture(count)
        with redirect_stdout(io.StringIO()):
            outputs = delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        self.assertEqual(outputs['article_count'], 7)  # Translation/chart handoff remains complete.
        source = delivery.read_json(self.workspace / 'pdf-source.json')
        self.assertEqual(set(source), {'schema_version', 'source_run_id', 'date_folder', 'manifest_sha256',
                                       'source_report_count', 'context_sha256', 'article_receipt_sha256'})
        self.assertEqual(source['source_report_count'], 7)
        self.assertEqual(source['manifest_sha256'], outputs['manifest_sha256'])
        self.assertEqual(source['article_receipt_sha256'], delivery.digest(
            (self.workspace / 'checkpoint' / 'articles' / delivery.ARTICLE_RECEIPT).read_bytes()))
        environment = {'DELIVERY_MANIFEST_SHA256': outputs['manifest_sha256'],
                       'DELIVERY_CONTEXT_SHA256': outputs['context_sha256']}
        consumer = self.harness.root / 'policy-dispatch'
        consumer.mkdir()
        with patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'b' * 40)), redirect_stdout(io.StringIO()):
            delivery.restore_delivery(consumer, self.config, environment, self.store, 'private')

        def build(report_dir, index, *args):
            title = f'Fixture {index}'
            return {'title': title, 'wechat_title': title, 'raw_title': title,
                'article': {'title': title, 'author': 'KC', 'content': f'<p>Body {index}</p>', 'thumb_media_id': 'THUMB'},
                'institution_name': 'Fixture', 'source_report_name': f'fixture-{index}.pdf',
                'report_dir': str(report_dir), 'content_chars': 100, 'content_bytes': 200,
                'visible_text_chars': 100, 'inline_images': [], 'body_image_count': 0,
                'source_image_count': 0, 'source_image_sha256': [],
                'cover_image': '', 'title_decision': {}}

        with ExitStack() as stack, redirect_stdout(io.StringIO()):
            stack.enter_context(patch.dict(delivery.os.environ, {
                'PORTAL_SITE_URL': 'https://private.example.invalid', 'WECHAT_MP_APPID': 'TEST', 'WECHAT_MP_APPSECRET': 'TEST'}))
            token = Mock(return_value='TOKEN')
            readback = {'ok': True, 'article_count': 7-count, 'matches_editorial_contract': True,
                        'matches_expected_article_count': True, 'matches_expected_titles': True}
            for name, value in {'get_stable_access_token': token, 'build_article': build,
                                'pacing_sleep': Mock(), 'DEFAULT_TRAILING_IMAGE': '',
                                'find_recent_draft_by_titles': Mock(return_value=''),
                                'verify_draft_get': Mock(side_effect=lambda *args: {**readback, 'article_count': args[4]})}.items():
                stack.enter_context(patch.object(uploader, name, value))
            post = stack.enter_context(patch.object(api_module, 'post_wechat_json', return_value=object()))
            stack.enter_context(patch.object(api_module, 'parse_wechat_json', side_effect=[{'media_id': f'ELIGIBLE_ACK_{index}'} for index in range(3)]))
            receipt = delivery.upload_wechat(consumer, self.store, 'private')
            self.assertTrue(delivery.save_receipts(consumer, self.store, 'private'))
            if count == 7:
                token.assert_not_called()
                post.assert_not_called()
            else:
                self.assertEqual(post.call_count, (7 - count + 2) // 3)
        self.assertEqual((receipt['source_report_count'], receipt['article_count'], receipt['policy_excluded_count'],
                          receipt['accounted_report_count']), (7, 7-count, count, 7))
        return consumer, environment

    def test_real_policy_exclusion_delivers_remaining_six_and_rejects_forged_partition(self):
        consumer, _ = self.run_policy_fixture(1)
        path = delivery.receipt_root(consumer, self.context) / 'wechat_draft_summary.json'
        summary = delivery.read_json(path)
        self.assertEqual(summary['skipped_title_policy'][0]['skip_reason'], 'nomura_sensitive_report')
        mutations = []
        wrong_reason = copy.deepcopy(summary)
        wrong_reason['skipped_title_policy'][0]['skip_reason'] = 'invented_policy'
        mutations.append(wrong_reason)
        forged_allowed = copy.deepcopy(summary)
        record = forged_allowed['skipped_title_policy'][0]
        allowed = forged_allowed['articles'][0]['report_dir']
        record.update(report_dir=allowed, wechat_markdown=allowed + '/wechat_article.md')
        mutations.append(forged_allowed)
        missing = copy.deepcopy(summary)
        missing.update(skipped_title_policy=[], skipped_title_policy_count=0)
        mutations.append(missing)
        duplicate = copy.deepcopy(summary)
        duplicate['skipped_title_policy'] *= 2
        duplicate['skipped_title_policy_count'] = 2
        mutations.append(duplicate)
        duplicate_delivered = copy.deepcopy(summary)
        duplicate_delivered['articles'][0] = duplicate_delivered['articles'][1]
        mutations.append(duplicate_delivered)
        omitted_delivered = copy.deepcopy(summary)
        omitted_delivered['articles'].pop()
        mutations.append(omitted_delivered)
        generation_skip = copy.deepcopy(summary)
        generation_skip['skipped_generation_failure_count'] = 1
        mutations.append(generation_skip)
        forged_figures = copy.deepcopy(summary)
        forged_figures['articles'][0].update(source_image_count=1, source_image_sha256=['f' * 64])
        mutations.append(forged_figures)
        for index, changed in enumerate(mutations):
            delivery.write_json(path, changed)
            with self.subTest(index=index), self.assertRaises(delivery.DeliveryError):
                delivery.validate_delivery(consumer)
        delivery.write_json(path, summary)
        self.add_policy_fixture(1, root=consumer / 'checkpoint/articles', generation_failure=True)
        with self.assertRaisesRegex(delivery.DeliveryError, 'generation_failure_present'):
            delivery.validate_delivery(consumer)

    def test_all_policy_blocked_roundtrip_records_zero_real_delivery_without_api_calls(self):
        consumer, environment = self.run_policy_fixture(7)
        root = delivery.receipt_root(consumer, self.context)
        summary = delivery.read_json(root / 'wechat_draft_summary.json')
        self.assertEqual((summary['status'], summary['drafts'], summary['articles']), ('skipped_title_policy', [], []))
        self.assertTrue((root / 'wechat_delivery_receipt.json').is_file())
        restored = self.harness.root / 'policy-next-dispatch'
        restored.mkdir()
        with patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'b' * 40)), redirect_stdout(io.StringIO()):
            delivery.restore_delivery(restored, self.config, environment, self.store, 'private')
        receipt = delivery.validate_delivery(restored)
        self.assertEqual((receipt['source_report_count'], receipt['article_count'], receipt['policy_excluded_count']), (7, 0, 7))
        # The Blog loader scans payloads independently of summary.json. A stale
        # payload must not become publishable merely because every source skipped.
        delivery.write_json(delivery.receipt_root(restored, self.context) / 'draft_payload_stale.json',
                            {'articles': [{'title': 'Stale', 'content': '<p>Old body</p>'}]})
        with self.assertRaisesRegex(delivery.DeliveryError, 'unaccounted_archive_payload'):
            delivery.validate_delivery(restored)

    def test_full_real_source_generation_archive_restore_and_existing_receipts_across_dispatch(self):
        with redirect_stdout(io.StringIO()):
            outputs = delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        self.assertEqual(outputs['article_count'], 7)
        self.assertTrue(outputs['article_handoff_prefix'].endswith('/articles'))
        self.assertIn(outputs['article_handoff_prefix'] + '/shard_0.tar.gz', self.store.objects)
        environment = {'DELIVERY_MANIFEST_SHA256': outputs['manifest_sha256'],
                       'DELIVERY_CONTEXT_SHA256': outputs['context_sha256']}
        consumer = self.harness.root / 'another-dispatch'
        consumer.mkdir()
        with patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'b' * 40)), \
             redirect_stdout(io.StringIO()):
            delivery.restore_delivery(consumer, self.config, environment, self.store, 'private')
        self.assertEqual(delivery.article_receipt(consumer, self.context), self.receipt)
        self.assertEqual(len(list((consumer / 'xhs/261003/shard_0').glob('*/wechat_article.md'))), 7)
        import push_portal_translated_to_wechat_drafts as api_module
        articles = [{'title': f'Article {index}', 'author': 'KC', 'content': f'<p>Body {index}</p>'}
                    for index in range(7)]
        root = delivery.receipt_root(consumer, self.context)
        delivery.write_json(root / 'draft_payload_01.json', {'articles': articles})
        summary = {'date_folder': '261003', 'dry_run': False, 'publish': False, 'status': 'verified',
                   'input_selected_count': 7, 'selected_count': 7, 'skipped_title_policy_count': 0,
                   'skipped_generation_failure_count': 0, 'draft_count': 1,
                   'articles': [{'report_dir': row['directory']} for row in self.receipt['reports']],
                   'drafts': [{'media_id': 'ACCEPTED', 'group_key': api_module.draft_group_key(articles),
                       'payload': '/old/runner/draft_payload_01.json', 'status': 'verified', 'article_count': 7,
                       'draft_get': {'ok': True, 'article_count': 7, 'matches_editorial_contract': True,
                           'matches_expected_article_count': True, 'matches_expected_titles': True}}]}
        delivery.write_json(root / 'wechat_draft_summary.json', summary)
        accepted = delivery.validate_delivery(consumer)
        self.assertEqual(accepted['article_count'], 7)
        self.assertEqual(accepted['verified_articles_by_account'], {'kc': 7})
        self.assertEqual(accepted['verified_drafts_by_account'], {'kc': 1})
        self.assertEqual(accepted['draft_article_counts_by_account'], {'kc': [7]})
        self.assertFalse(any(name in json.dumps(accepted) for name in
                             ('media_id', 'payload', 'report_dir', 'wechat_title', 'content')))
        import random
        assets = root / '_assets'
        assets.mkdir()
        (assets / 'large-cache.jpg').write_bytes(random.Random(17).randbytes(512 * 1024))
        with redirect_stdout(io.StringIO()):
            self.assertTrue(delivery.save_receipts(consumer, self.store, 'private'))
        receipt_key = delivery.context_prefix(self.context) + '/wechat-receipts.tar.gz'
        full_archive = self.store.objects[receipt_key]
        with redirect_stdout(io.StringIO()):
            self.assertTrue(delivery.save_receipts(consumer, self.store, 'private', include_media=False))
        compact_archive = self.store.objects[receipt_key]
        self.assertLess(len(compact_archive), len(full_archive) // 10)
        import tarfile
        with tarfile.open(fileobj=io.BytesIO(compact_archive), mode='r:gz') as archive:
            self.assertFalse(any('_assets' in Path(member.name).parts for member in archive.getmembers()))
        with tarfile.open(fileobj=io.BytesIO(full_archive), mode='r:gz') as archive:
            self.assertTrue(any(member.name.endswith('large-cache.jpg') for member in archive.getmembers()))
        next_consumer = self.harness.root / 'next-dispatch'
        next_consumer.mkdir()
        with patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'b' * 40)), \
             redirect_stdout(io.StringIO()):
            delivery.restore_delivery(next_consumer, self.config, environment, self.store, 'private')
        restored = delivery.receipt_root(next_consumer, self.context)
        self.assertEqual(api_module.saved_draft_receipt(restored, articles)['media_id'], 'ACCEPTED')
        self.assertEqual(delivery.validate_delivery(next_consumer)['article_count'], 7)
        for key, value in (('selected_count', 6), ('status', 'skipped_no_xhs_wechat_articles'), ('dry_run', True)):
            broken = dict(summary, **{key: value})
            delivery.write_json(root / 'wechat_draft_summary.json', broken)
            with self.subTest(key=key), self.assertRaises(delivery.DeliveryError):
                delivery.validate_delivery(consumer)
        broken = copy.deepcopy(summary)
        broken['drafts'][0]['draft_get']['matches_editorial_contract'] = False
        delivery.write_json(root / 'wechat_draft_summary.json', broken)
        with self.assertRaises(delivery.DeliveryError):
            delivery.validate_delivery(consumer)

    def test_invalid_full_package_never_overwrites_durable_checkpoint(self):
        with redirect_stdout(io.StringIO()):
            delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        before = dict(self.store.objects)
        article = next((self.workspace / 'checkpoint/articles').glob('*/wechat_article.md'))
        article.write_text('corrupt body')
        with self.assertRaises(Exception):
            delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        self.assertEqual(self.store.objects, before)

    def test_actual_delivery_wrapper_persists_ack_before_readback_and_reuses_across_dispatch(self):
        from contextlib import ExitStack
        import push_xhs_notes_to_wechat_drafts as uploader
        import push_portal_translated_to_wechat_drafts as api_module
        with redirect_stdout(io.StringIO()):
            outputs = delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        environment = {'DELIVERY_MANIFEST_SHA256': outputs['manifest_sha256'],
                       'DELIVERY_CONTEXT_SHA256': outputs['context_sha256']}

        def build(report_dir, index, *args):
            title = f'Fixture article {index}'
            return {'title': title, 'wechat_title': title, 'raw_title': title,
                'article': {'title': title, 'author': 'KC', 'content': f'<p>Source body {index}</p>', 'thumb_media_id': 'THUMB'},
                'institution_name': 'Fixture', 'source_report_name': f'source-{index}.pdf',
                'report_dir': str(report_dir), 'content_chars': 100, 'content_bytes': 200,
                'visible_text_chars': 100, 'inline_images': [], 'body_image_count': 0,
                'source_image_count': 0, 'source_image_sha256': [],
                'cover_image': '', 'title_decision': {}}

        def check_ack(*args):
            key = delivery.context_prefix(self.context) + '/wechat-receipts.tar.gz'
            self.assertIn(key, self.store.objects)
            return {'ok': False}

        with ExitStack() as stack, redirect_stdout(io.StringIO()):
            stack.enter_context(patch.dict(delivery.os.environ, {
                'PORTAL_SITE_URL': 'https://private.example.invalid', 'WECHAT_MP_APPID': 'TEST', 'WECHAT_MP_APPSECRET': 'TEST'}))
            for name, value in {'get_stable_access_token': Mock(return_value='TOKEN'), 'build_article': build,
                                'pacing_sleep': Mock(), 'DEFAULT_TRAILING_IMAGE': '',
                                'find_recent_draft_by_titles': Mock(return_value='')}.items():
                stack.enter_context(patch.object(uploader, name, value))
            post = stack.enter_context(patch.object(api_module, 'post_wechat_json', return_value=object()))
            stack.enter_context(patch.object(api_module, 'parse_wechat_json', side_effect=[{'media_id': f'DURABLE_ACK_{index}'} for index in range(3)]))
            publish = stack.enter_context(patch.object(uploader, 'submit_publish'))
            for index in range(2):
                consumer = self.harness.root / f'dispatch-{index}'
                consumer.mkdir()
                with patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'b' * 40)):
                    delivery.restore_delivery(consumer, self.config, environment, self.store, 'private')
                if index == 0:
                    with patch.object(uploader, 'verify_draft_get', side_effect=check_ack), self.assertRaises(api_module.WeChatError):
                        delivery.upload_wechat(consumer, self.store, 'private')
                else:
                    readback = {'ok': True, 'article_count': 7, 'matches_editorial_contract': True,
                                'matches_expected_article_count': True, 'matches_expected_titles': True}
                    with patch.object(uploader, 'verify_draft_get', side_effect=lambda *args: {**readback, 'article_count': args[4]}):
                        self.assertEqual(delivery.upload_wechat(consumer, self.store, 'private')['article_count'], 7)
                    delivery.save_receipts(consumer, self.store, 'private')
            self.assertEqual(post.call_count, 3)
            publish.assert_not_called()

    def test_changed_handoff_cannot_overwrite_generation_or_create_more_articles(self):
        with redirect_stdout(io.StringIO()):
            delivery.save_generation(self.workspace, self.store, 'private', complete=True)
        from private_workflow_handoff import upload_directory
        with redirect_stdout(io.StringIO()):
            upload_directory(self.source.output,
                '_private-workflow-handoff/mineru-market-sources/999/261003/shard_0.tar.gz',
                client=self.store, bucket='private')
        before = dict(self.store.objects)
        changed = dict(self.context, source_handoff_run_id='999', handoff_execution_sha='e' * 40)
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(delivery, 'authenticated_context', return_value=('a' * 40, 'e' * 40)), \
             patch.object(delivery, 'validate_source', return_value=changed), redirect_stdout(io.StringIO()), \
             self.assertRaisesRegex(delivery.DeliveryError, 'generation_checkpoint_source_changed'):
            delivery.prepare(Path(directory), dict(self.config, SOURCE_HANDOFF_RUN_ID='999'), {}, self.store, 'private')
        # Only the immutable date/manifest ownership claim may have been added.
        for key, value in before.items():
            self.assertEqual(self.store.objects[key], value)


if __name__ == '__main__':
    unittest.main()
