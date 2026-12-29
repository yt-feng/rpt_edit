"""Offline checks for the zero-delivery, post-payment Daily recovery route."""
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import Mock, patch
import zipfile
import yaml

import resume_daily_after_balance as recovery

NOW = datetime(2026, 12, 25, 1, tzinfo=timezone.utc)
DAY = '261224'
REPO = 'owner/repo'
TITLE = f'Recover report articles {DAY} from Daily 42'


class DraftRecovery(unittest.TestCase):
    def setUp(self):
        self.daily = dict(id=42, run_attempt=1, status='completed', conclusion='failure', head_sha='b' * 40,
                        display_title=recovery.title_for(DAY), head_branch='main', event='workflow_dispatch',
                        path='.github/workflows/dropbox-latest-pdf-to-xhs-sharded.yml',
                        created_at='2026-12-24T16:04:52Z', repository=dict(full_name=REPO),
                        head_repository=dict(full_name=REPO))
        self.jobs = []
        for name, conclusion, steps in [
            (recovery.PUBLISHER, 'failure', [('Initialize progressive WeChat delivery plan', 'success')]),
            (recovery.GATE, 'failure', []),
            ('recover-market-sources', 'success', [('Save complete recovered MinerU sources to private R2', 'success')]),
            (recovery.GENERATE, 'failure', [
                ('Authenticate original upload and restore exact recovery sources', 'success'),
                ('Generate only missing bound report articles', 'failure'),
                ('Save generation progress even after interruption', 'success')]),
            ('deliver-recovered-report-articles / deliver', 'skipped', []),
            ('push-portal-translated-wechat-drafts', 'skipped', []),
        ]:
            self.jobs.append(dict(name=name, id=1 + len(self.jobs), conclusion=conclusion, run_id=42,
                                  head_sha=self.daily['head_sha'], steps=[dict(name=n, conclusion=c) for n, c in steps]))
        self.state = dict(state='partial', ready_source_count=0, article_count=0, draft_count=0,
                          verified_drafts_by_account={'account': 0})
        self.gate = dict(WECHAT_ENABLED='true', WECHAT_PUBLISH='false', WECHAT_SOURCE='xhs_notes', SELECTED_COUNT='27')
        self.usage = dict(kind='deepseek_http_attempt', run_id='42', run_attempt='1', job='process-shard',
                          stage='report-notes', operation='wechat_flash_reading', http_status=402, outcome='http_error')
        self.previous = []
        self.github = Mock(repository=REPO)
        self.github.api.side_effect = self.api
        self.probe = self.enterContext(patch.object(recovery, 'probe'))
        self.probe.return_value = {'checks': [{'status': 'healthy'}]}
        self.cli = self.enterContext(patch.object(recovery.subprocess, 'run', side_effect=self.gh))
        self.submit = Mock(side_effect=self.success)

    def api(self, path, *, raw=False):
        if path == 'actions/runs/42':
            return self.daily.copy()
        if path.startswith('actions/workflows/recover-report-article-delivery.yml/runs?'):
            return dict(total_count=len(self.previous), workflow_runs=self.previous)
        if path == 'actions/runs/42/attempts/1/jobs?per_page=100':
            return dict(total_count=len(self.jobs), jobs=self.jobs)
        if path == 'actions/jobs/1/logs' and raw:
            return '\n'.join('2026-12-25T00:00:00Z ' + json.dumps(row) for row in [
                dict(state='plan_ready', plan_sha256='a' * 64), self.state])
        if path == 'actions/jobs/2/logs' and raw:
            return '\n'.join(f'2026-12-25T00:00:00Z   {k}: {v}' for k, v in self.gate.items())
        if path == 'actions/runs/42/artifacts?per_page=100&page=1':
            return dict(total_count=1, artifacts=[dict(id=12, expired=False, size_in_bytes=1200,
                        name='deepseek-usage-process-shard-shard-0-42-1', workflow_run=dict(id=42))])
        self.fail(path)

    def gh(self, command, **kwargs):
        self.assertEqual(command, ['gh', 'api', f'repos/{REPO}/actions/artifacts/12/zip'])
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('2026-12-24/' + 'c' * 32 + '.json', json.dumps(self.usage))
        return subprocess.CompletedProcess(command, 0, stdout=data.getvalue())

    def success(self, github, inputs):
        self.previous.append(dict(id=54, display_title=TITLE + ' [drafts only]'))

    def check(self):
        return recovery.resume(self.github, '42', DAY, NOW, submit=self.submit, sleep=lambda _: None)

    def test_exact_resume_and_later_wake_does_not_repeat(self):
        self.assertEqual(self.check(), 'recovery_confirmed 54')
        self.assertIn('already_attempted', self.check())
        self.submit.assert_called_once_with(self.github, dict(source_run_id='42', source_handoff_run_id='42',
            date_folder=DAY, expected_articles='27', source_kind='mineru-recovery', upload_wechat=True, drafts_only=True))
        self.assertEqual(self.probe.call_args.args[0], ['deepseek:DEEPSEEK_REPORT_NOTES_API_KEY'])

    def test_existing_normal_or_draft_recovery_is_terminal(self):
        current = f'Batch recovery {DAY} from 42'
        for title in (TITLE, TITLE + ' [drafts only]', current, current + ' [partial]'):
            self.previous[:] = [dict(id=99, display_title=title)]
            self.assertIn('already_attempted', self.check())
        self.submit.assert_not_called()
        self.probe.assert_not_called()

    def test_no_fresh_attempt_with_exhausted_or_uncertain_account(self):
        for status in ('exhausted', 'payment_required', 'transport_error', 'invalid_key', 'malformed_response'):
            self.probe.return_value = {'checks': [{'status': status}]}
            self.assertIn('waiting_for_report_notes_balance', self.check())
        self.submit.assert_not_called()

    def test_partial_or_successful_publisher_and_wrong_modes_are_never_replayed(self):
        for key, value in [('article_count', 1), ('draft_count', 1), ('state', 'complete'),
                           ('verified_drafts_by_account', {'account': 1}), ('ready_source_count', 1)]:
            with patch.dict(self.state, {key: value}):
                self.check()
        for key, value in [('WECHAT_ENABLED', 'false'), ('WECHAT_PUBLISH', 'true'),
                           ('WECHAT_SOURCE', 'portal_translated'), ('SELECTED_COUNT', '0')]:
            with patch.dict(self.gate, {key: value}):
                self.check()
        for job in self.jobs:
            with patch.dict(job, conclusion='cancelled'):
                self.check()
        for step in self.jobs[3]['steps']:
            with patch.dict(step, conclusion='skipped'):
                self.check()
        self.submit.assert_not_called()
        self.probe.assert_not_called()

    def test_only_a_bound_flash_402_can_resume(self):
        for key, value in [('http_status', 503), ('stage', 'selection'), ('operation', 'translate'),
                           ('run_id', '43'), ('run_attempt', '2'), ('outcome', 'success')]:
            with patch.dict(self.usage, {key: value}):
                self.check()
        self.submit.assert_not_called()
        self.probe.assert_not_called()

    def test_wrong_date_rerun_or_foreign_branch_ignored(self):
        for key, value in [('head_branch', 'patch'), ('run_attempt', 2), ('status', 'in_progress'),
                           ('head_repository', dict(full_name='other/repo')), ('display_title', 'unrelated')]:
            with patch.dict(self.daily, {key: value}):
                self.check()
        recovery.resume(self.github, '42', DAY, NOW + timedelta(days=1), submit=self.submit)
        self.submit.assert_not_called()

    def test_concurrent_recovery_before_dispatch(self):
        def concurrent(*args, **kwargs):
            self.success(None, None)
            return {'checks': [{'status': 'low_balance'}]}
        self.probe.side_effect = concurrent
        self.assertEqual(self.check(), 'recovery_state_changed')
        self.submit.assert_not_called()

    def test_uncertain_post_is_read_back_without_second_post(self):
        self.submit.side_effect = None
        with self.assertRaisesRegex(ValueError, 'dispatch_unconfirmed'):
            self.check()
        self.submit.assert_called_once()
        self.cli.side_effect = subprocess.TimeoutExpired('gh', 35)
        self.cli.reset_mock()
        recovery.dispatch(self.github, self.submit.call_args.args[1])
        self.cli.assert_called_once()
        self.assertIn('POST', self.cli.call_args.args[0])
        self.assertTrue(json.loads(self.cli.call_args.kwargs['input'])['inputs']['drafts_only'])

    def test_separate_wake_step_uses_only_notes_slot(self):
        root = Path(__file__).resolve().parents[1]
        config = yaml.safe_load((root / recovery.WAKEUP).read_text())
        step = config['jobs']['wake']['steps'][-1]
        self.assertEqual(step['if'], "steps.source.outputs.failed_daily != ''")
        self.assertEqual(step['env'][recovery.SLOT], '${{ secrets.DEEPSEEK_REPORT_NOTES_API_KEY }}')
        self.assertNotIn('DROPBOX', str(step['env']))


if __name__ == '__main__':
    unittest.main()
