"""Offline checks of the exact failed-run recovery path."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import restore_failed_institution_sources as recovery


class RestoreFailedIntakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.payload = b'%PDF-original'
        self.source = 'https://www.oecd.org/report'
        self.key = 'oecd:' + self.source
        self.row = {'date': '261201', 'institution': 'oecd', 'source_page_url': self.source,
                    'pdf_url': self.source + '.pdf', 'published': '2026-11-30',
                    'local_filename': f'OECD_report_{recovery.short_hash(self.key)}.pdf',
                    'bytes': len(self.payload), 'sha256': recovery.digest(self.payload)}
        self.raw = json.dumps({'date': '261201', 'downloaded_count': 1, 'downloaded': [self.row]}).encode()
        self.manifest = self.root / recovery.MANIFEST
        self.manifest.write_bytes(self.raw)

    def read(self):
        return recovery.read_manifest(self.manifest, '261201', recovery.digest(self.raw))

    def test_restores_same_pdf_and_unmodified_producer_manifest(self):
        raw, _, bindings, _ = self.read()
        cache = Mock()
        cache.get.return_value = self.payload
        out = self.root / 'restored'
        recovery.restore(cache, out, raw, bindings)
        self.assertEqual((out / self.row['local_filename']).read_bytes(), self.payload)
        self.assertEqual((out / recovery.MANIFEST).read_bytes(), self.raw)
        with self.assertRaisesRegex(ValueError, 'output must be empty'):
            recovery.restore(cache, out, raw, bindings)

    def test_rejects_changed_manifest_or_unproven_feed_identity(self):
        with self.assertRaisesRegex(ValueError, 'checksum changed'):
            recovery.read_manifest(self.manifest, '261201', '0' * 64)
        self.row['local_filename'] = 'OECD_wrong_00000000.pdf'
        self.raw = json.dumps({'date': '261201', 'downloaded_count': 1, 'downloaded': [self.row]}).encode()
        self.manifest.write_bytes(self.raw)
        with self.assertRaisesRegex(ValueError, 'feed identity unavailable'):
            self.read()

    def test_records_exact_seen_keys_and_appends_archive_idempotently(self):
        _, rows, _, seen_keys = self.read()
        seen = self.root / 'seen_state.json'
        seen.write_text('{"version":1,"items":{"existing":{"status":"downloaded"}}}')
        for _ in range(2):
            recovery.record_handoff(self.root, '261201', rows, seen_keys)
        self.assertEqual(json.loads(seen.read_bytes())['items'], {
            'existing': {'status': 'downloaded'}, self.key: {'first_seen': '2026-12-01', 'status': 'downloaded'}})
        self.assertEqual(len((self.root / 'institution_pdf_archive.jsonl').read_text().splitlines()), 1)

    def test_legacy_opaque_guid_preserves_original_bytes_and_future_deduplication(self):
        feed_key = 'worldbank:document-guid-42'
        source = 'http://documents.worldbank.org/curated/en/1234'
        title = 'Archived report'
        filename_hash = recovery.short_hash(feed_key)
        token = recovery.INSTITUTIONS['worldbank']['token']
        row = dict(self.row, institution='worldbank', source_page_url=source, title=title,
                   local_filename=f'{token}_{recovery.slug(title)}_{filename_hash}.pdf',
                   pdf_url='https://documents1.worldbank.org/report.pdf')
        self.raw = json.dumps({'date': '261201', 'downloaded_count': 1, 'downloaded': [row]}).encode()
        self.manifest.write_bytes(self.raw)
        _, rows, _, seen_keys = self.read()
        expected = recovery.recovered_publication_key('worldbank', source, row['published'], filename_hash)
        self.assertEqual(seen_keys, {expected: row['local_filename']})
        self.assertTrue(recovery.handoff_already_recorded(rows, seen_keys, {feed_key: {'status': 'downloaded'}}))
        self.assertFalse(recovery.handoff_already_recorded(rows, seen_keys, {feed_key: {'status': 'pending'}}))
        recovery.record_handoff(self.root, '261201', rows, seen_keys)
        marker = json.loads((self.root / 'seen_state.json').read_text())['items']
        self.assertTrue(recovery.handoff_already_recorded(rows, seen_keys, marker))
        self.assertEqual(marker[expected]['status'], 'downloaded')

    def test_rejects_sources_that_already_reached_wechat(self):
        repo = 'owner/repo'
        run = {'id': 42, 'path': recovery.WORKFLOW, 'head_branch': 'main', 'status': 'completed',
               'conclusion': 'failure', 'run_attempt': 1, 'head_repository': {'full_name': repo}}
        jobs = {'total_count': 2, 'jobs': [
            {'name': 'fetch-and-build', 'conclusion': 'failure', 'steps': [{
                'name': 'Extract source data and original images without paid generation', 'conclusion': 'failure'}]},
            {'name': 'upload-wechat-drafts', 'conclusion': 'skipped'}]}
        name = 'institution-pdf-run-261201-42'
        artifacts = {'total_count': 1, 'artifacts': [{'name': name, 'expired': False, 'size_in_bytes': 1000}]}
        read = {f'actions/runs/42/artifacts?name={name}': artifacts,
                'actions/runs/42/attempts/1/jobs?per_page=100': jobs, 'actions/runs/42': run}.__getitem__
        self.assertEqual(recovery.verify_failed_run(repo, '42', '261201', read), name)
        jobs['jobs'][1]['conclusion'] = 'failure'
        with self.assertRaisesRegex(ValueError, 'did not fail before'):
            recovery.verify_failed_run(repo, '42', '261201', read)

    def test_translation_timeout_can_reuse_the_intake_when_no_attempt_reached_handoff(self):
        repo, name = 'owner/repo', 'institution-pdf-run-261201-42'
        run = {'id': 42, 'path': recovery.WORKFLOW, 'head_branch': 'main', 'status': 'completed',
               'conclusion': 'failure', 'run_attempt': 2, 'head_repository': {'full_name': repo}}
        handoff_step = 'Upload translated documents to private storage'
        earlier_handoff = {'name': handoff_step, 'conclusion': 'skipped'}
        latest_handoff = dict(earlier_handoff)
        upload = {'name': 'upload-wechat-drafts', 'conclusion': 'skipped'}
        earlier = {'total_count': 2, 'jobs': [
            {'name': 'fetch-and-build', 'steps': [earlier_handoff]}, dict(upload)]}
        latest = {'total_count': 2, 'jobs': [
            {'name': 'fetch-and-build', 'conclusion': 'failure', 'steps': [
                {'name': 'Extract source data and original images without paid generation', 'conclusion': 'success'},
                {'name': 'Build translated documents', 'conclusion': 'failure'}, latest_handoff]}, upload]}
        artifacts = {'total_count': 1, 'artifacts': [{'name': name, 'expired': False, 'size_in_bytes': 1000}]}
        read = {f'actions/runs/42/artifacts?name={name}': artifacts, 'actions/runs/42': run,
                'actions/runs/42/attempts/1/jobs?per_page=100': earlier,
                'actions/runs/42/attempts/2/jobs?per_page=100': latest}.__getitem__
        self.assertEqual(recovery.verify_failed_run(repo, '42', '261201', read), name)
        earlier_handoff['name'] = 'Upload translated reports to private R2 handoff'
        upload['name'] = 'Upload drafts'
        self.assertEqual(recovery.verify_failed_run(repo, '42', '261201', read), name)
        for handoff in (earlier_handoff, latest_handoff):
            with self.subTest(handoff=handoff):
                handoff['conclusion'] = 'success'
                with self.assertRaisesRegex(ValueError, 'handoff'):
                    recovery.verify_failed_run(repo, '42', '261201', read)
                handoff['conclusion'] = 'skipped'

    def test_scheduled_failure_must_be_recorded_by_the_interrupted_job_before_handoff(self):
        repo, name = 'owner/repo', 'institution-pdf-run-261201-42'
        run = dict(id=42, path=recovery.WORKFLOW, head_branch='main', status='completed',
                   event='schedule', conclusion='success', run_attempt=1, head_repository=dict(full_name=repo))
        marker = dict(name='Record incomplete scheduled work', conclusion='success')
        extract = dict(name='Extract source data and original images without paid generation', conclusion='failure')
        prepare = dict(name='prepare-institution', conclusion='failure', steps=[extract, marker])
        build = dict(name='fetch-and-build', conclusion='skipped')
        upload = dict(name='upload-wechat-drafts', conclusion='skipped')
        jobs = [prepare, build, upload]
        read = {'actions/runs/42': run, 'actions/runs/42/attempts/1/jobs?per_page=100': dict(total_count=3, jobs=jobs),
                f'actions/runs/42/artifacts?name={name}': dict(total_count=1, artifacts=[
                    dict(name=name, expired=False, size_in_bytes=1000)])}

        def verify():
            return recovery.verify_failed_run(repo, '42', '261201', read.__getitem__)

        self.assertEqual(verify(), name)
        with patch.dict(marker, conclusion='skipped'), self.assertRaises(ValueError):
            verify()
        prepare.update(conclusion='success', steps=[dict(extract, conclusion='success')])
        render = dict(name='Translate and render the selected report', conclusion='failure')
        jobs.append(dict(name='translate-institution-report (0)', conclusion='failure', steps=[render, marker]))
        read['actions/runs/42/attempts/1/jobs?per_page=100']['total_count'] = len(jobs)
        self.assertEqual(verify(), name)
        for obj, change in ((run, dict(event='workflow_dispatch')), (marker, dict(conclusion='skipped')),
                            (render, dict(conclusion='success')), (upload, dict(conclusion='success')),
                            (build, dict(conclusion='success'))):
            with patch.dict(obj, change), self.assertRaises(ValueError):
                verify()


if __name__ == '__main__':
    unittest.main()
