"""Only stopped replay groups with authenticated checkpoints can fan out."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import continue_recovered_report_pdfs as resume
import private_translation_checkpoint as checkpoint
from test_replay_report_translation_shards import plan_fixture


class ContinueTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan_fixture(7)
        self.plan['source_prefix'] = 'private/original/articles'
        self.github = Mock()
        repository = {'full_name': 'example/repo'}
        self.github.api.return_value = {
            'id': 33, 'run_attempt': 1, 'head_sha': 'a' * 40, 'head_branch': 'main',
            'path': '.github/workflows/replay-report-translation-shards.yml',
            'event': 'workflow_dispatch', 'repository': repository, 'head_repository': repository,
            'display_title': 'Replay PDF shards from recovered articles for 260920 from 11',
        }
        self.job = {
            'name': 'replay-shard (1)', 'id': 300, 'run_id': 33, 'head_sha': 'a' * 40,
            'status': 'completed', 'conclusion': 'failure',
            'steps': [
                {'name': 'Render failed PDF shard using original global indices', 'conclusion': 'failure'},
                {'name': 'Preserve completed translation segments even on failure', 'conclusion': 'success'},
            ],
        }
        scope = resume.checkpoint_scope(self.plan, 1)
        values = {'SOURCE_RUN_ID': '11', 'ARTICLE_RECOVERY_RUN_ID': '22', 'DATE_FOLDER': '260920',
                  'PLAN_SHA256': self.plan['plan_sha256'], 'SHARD_INDEX': '1',
                  'SOURCE_PREFIX': self.plan['source_prefix'], 'TRANSLATION_CHECKPOINT_SCOPE': scope}
        self.log = ''.join(f'2026-01-01T00:00:00Z   {key}: {value}\r\n' for key, value in values.items())
        self.log += f'2026-01-01T02:00:00Z Uploaded private handoff: key={checkpoint.checkpoint_key(scope, "260920")}, files=12, bytes=99\r\n'
        self.github.raw.return_value = self.log.encode()

    def requested(self):
        with patch.object(resume, 'GitHub', return_value=self.github), patch.object(resume, 'attempt_jobs', return_value=[self.job]):
            return resume.verified_reports('example/repo', '33', '11', '22', self.plan, [1])

    def test_only_expands_the_requested_stopped_group(self):
        self.assertEqual(self.requested(), ([6, 7], []))
        self.job['status'] = 'in_progress'
        with self.assertRaisesRegex(ValueError, 'finished failed'):
            self.requested()
        self.job.update(status='completed', conclusion='success')
        with self.assertRaisesRegex(ValueError, 'finished failed'):
            self.requested()

    def test_unavailable_jobs_list_uses_bound_checks_and_still_requires_original_upload(self):
        run = self.github.api.return_value
        run['check_suite_id'] = 123
        self.job['run_attempt'] = 1
        self.github.repository = 'example/repo'
        check = {**self.job, 'app': {'slug': 'github-actions'}, 'check_suite': {'id': 123},
                 'details_url': 'https://github.com/example/repo/actions/runs/33/job/300'}
        responses = {
            'actions/runs/33': run,
            'check-suites/123/check-runs?filter=latest&per_page=100&page=1': {
                'total_count': 1, 'check_runs': [check],
            },
            'actions/jobs/300': self.job,
        }
        self.github.api.side_effect = responses.__getitem__
        args = ('example/repo', '33', '11', '22', self.plan, [1])
        with patch.object(resume, 'GitHub', return_value=self.github), patch.object(resume, 'attempt_jobs') as jobs:
            jobs.side_effect = resume.ExpansionError('recovered_github_json_invalid')
            self.assertEqual(resume.verified_reports(*args), ([6, 7], []))
            self.job['run_attempt'] = 2
            with self.assertRaisesRegex(ValueError, 'attempt'):
                resume.verified_reports(*args)
            self.job['run_attempt'] = 1
            self.github.raw.return_value = self.log.replace('files=12', 'files=0').encode()
            with self.assertRaisesRegex(ValueError, 'upload'):
                resume.verified_reports(*args)
            jobs.side_effect = resume.ExpansionError('recovered_jobs_incomplete')
            with self.assertRaisesRegex(resume.ExpansionError, 'incomplete'):
                resume.verified_reports(*args)

    def test_lost_runner_requires_official_annotation_and_verified_sibling(self):
        lost = {**self.job, 'name': 'replay-shard (0)', 'id': 301, 'steps': [
            {'name': 'Restore original shard translation checkpoint', 'conclusion': 'success'},
            {'name': 'Render failed PDF shard using original global indices', 'started_at': '2026-01-01T00:00:00Z'},
        ]}
        run = self.github.api.return_value
        annotations = [{'annotation_level': 'failure', 'message': 'The hosted runner lost communication with the server.'}]
        self.github.api.side_effect = lambda path: annotations if 'annotations' in path else run
        with patch.object(resume, 'GitHub', return_value=self.github), patch.object(resume, 'attempt_jobs', return_value=[lost, self.job]):
            args = ('example/repo', '33', '11', '22', self.plan)
            self.assertEqual(resume.verified_reports(*args, [0, 1]), (list(range(1, 8)), [0]))
            with self.assertRaisesRegex(ValueError, 'sibling'):
                resume.verified_reports(*args, [0])
            annotations.clear()
            with self.assertRaisesRegex(ValueError, 'no confirmed'):
                resume.verified_reports(*args, [0, 1])

    def test_changed_plan_or_unconfirmed_upload_stops_continuation(self):
        for old, new in (('files=12', 'files=0'), ('ARTICLE_RECOVERY_RUN_ID: 22', 'ARTICLE_RECOVERY_RUN_ID: 23'),
                         (self.plan['plan_sha256'], '0' * 64)):
            self.github.raw.return_value = self.log.replace(old, new).encode()
            with self.subTest(field=old), self.assertRaises(ValueError):
                self.requested()

    def test_seed_is_required_only_on_first_restore_and_never_written(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(checkpoint, 'restore') as restore, \
                patch.object(checkpoint, 'download_directory') as seed, \
                patch('sys.argv', ['checkpoint', 'restore', '--scope', 'one-report', '--seed-scope', 'parent',
                                   '--date-folder', '260920', '--directory', tmp]):
            restore.return_value = True
            checkpoint.main()
            seed.assert_not_called()
            restore.return_value = False
            checkpoint.main()
            seed.assert_called_once_with(checkpoint.checkpoint_key('parent', '260920'), Path(tmp))


if __name__ == '__main__':
    unittest.main()
