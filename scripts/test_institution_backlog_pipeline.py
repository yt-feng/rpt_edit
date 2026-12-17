"""Primary CLI and wrapper boundaries for explicit Institution dependency holds."""
import copy
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import institution_dependency_backlog as backlog
import mineru_task_ledger as m
from inspect_durable_mineru import failure_message_hash
import pdf_to_xhs_batch as primary
import run_pdf_to_xhs_in_batches as wrapper
from test_mineru_result_cache import MemoryR2, result_zip, S3Error

ERROR = {'err_code': 'FIXTURE_PARSE_FAILURE', 'err_msg': 'fixture terminal parse failure'}


class WithHeadR2(MemoryR2):
    def head_object(self, **kwargs):
        if kwargs['Key'] not in self.objects:
            raise S3Error('NoSuchKey', 404)
        value = copy.deepcopy(self.objects[kwargs['Key']])
        raw = value.pop('Body')
        return dict(value, ContentLength=len(raw))


class RecordingLedger(m.Ledger):
    def run(self, *args, **kwargs):
        self.run_modes.append(self.forbid_new_submissions)
        return super().run(*args, **kwargs)


class Provider:
    def __init__(self, items, *, unknown=False):
        self.items, self.unknown = items, unknown
        self.polls, self.posts, self.uploads = {}, 0, 0

    def submit(self, *args):
        self.posts += 1
        raise AssertionError('Accepted originals must never be resubmitted')

    def upload(self, *args):
        self.uploads += 1
        raise AssertionError('Accepted originals must never be uploaded')

    def poll(self, batch_id, token, timeout):
        self.polls[batch_id] = self.polls.get(batch_id, 0) + 1
        item = self.items[batch_id]
        # Pre-filter sees two complete tasks; the main pass observes a newly
        # reported terminal failure in the second root, while the first stays good.
        if batch_id == 'bad' and self.polls[batch_id] >= 2:
            error = dict(ERROR, err_msg='unknown new failure') if self.unknown else ERROR
            return [{'data_id': item['id'], 'state': 'failed', **error}]
        return [{'data_id': item['id'], 'state': 'done', 'full_zip_url': 'https://results.invalid/' + batch_id}]


class BacklogPipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.inputs = self.root/'pdfs'; self.inputs.mkdir()
        self.output = self.root/'out'; self.outcome = self.root/'outcome.json'
        self.seed_sources('institution')

    def seed_sources(self, scope):
        self.r2 = WithHeadR2(); self.store = m.R2Store(scope, client=self.r2, bucket='private-test')
        self.ledger = RecordingLedger(self.store, None, scope, 'https://mineru.net',
                                     {'model': 'vlm', 'language': 'en', 'ocr': True}, [('MINER_U', 'test-token')])
        self.ledger.run_modes = []
        items = {}
        self.sources = []
        for index, name in enumerate(('good', 'bad')):
            import fitz
            path = self.inputs/(name+'.pdf')
            with fitz.open() as document:
                document.new_page().insert_text((72, 72), name)
                path.write_bytes(document.tobytes(no_new_id=True))
            binding = self.ledger.bind(path, path.name); items[name] = binding
            key = 'batches/' + ('a' if name == 'good' else 'b') * 32
            row = {'schema': 1, 'key': key, 'scope': scope, 'endpoint': 'https://mineru.net',
                   'options': self.ledger.options, 'token_identity': next(iter(self.ledger.tokens)),
                   'files': [binding], 'state': 'terminal', 'batch_id': name}
            self.store.put(key, row)
            self.store.put('sources/'+binding['id'], {'schema': 1, 'binding': binding, 'batch_key': key})
            self.sources.append((path.resolve(), path.name))
        self.provider = Provider(items); self.ledger.provider = self.provider

    def run_primary(self, *extra_args, figure_producer=None, download_effect=None):
        argv = ['primary', '--input-dir', str(self.inputs), '--output-dir', str(self.output),
                '--chart-source-only', '--provider-outcome-path', str(self.outcome), *extra_args]
        institution = self.ledger.scope == 'institution'
        with (patch.object(sys, 'argv', argv),
              patch.dict(os.environ, {'MINER_U': 'test-token',
                                      'INSTITUTION_DEPENDENCY_BACKLOG': '1' if institution else '0'}),
              patch.object(backlog, 'ALLOWED', frozenset({failure_message_hash(ERROR)})),
              patch.object(primary, 'from_environment', return_value=self.ledger),
              patch.object(primary, 'download_once', return_value=result_zip(), side_effect=download_effect) as download,
              patch.object(primary, 'download_and_unzip', side_effect=AssertionError('Use source-bound result cache')),
              patch.object(primary, 'create_chart_source_assets', side_effect=figure_producer or (lambda *a, **k: [])),
              patch.object(primary, 'safe_generate_text', side_effect=AssertionError('No paid copy in source extraction')),
              patch.object(primary, 'log'), patch('sys.stderr', new_callable=io.StringIO)):
            code = primary.main()
            holds = backlog.configured(self.ledger)[1].entries() if institution else {}
        return code, download.call_count, holds

    def test_new_known_failure_defers_one_root_and_releases_complete_sibling(self):
        code, downloads, holds = self.run_primary()
        self.assertEqual(code, 0)
        self.assertEqual(self.ledger.run_modes, [False, True])
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))
        self.assertEqual(downloads, 1)
        self.assertEqual(len(list(self.output.rglob('source_mineru.md'))), 1)
        report = json.loads((self.output/'summary.json').read_text())
        self.assertEqual(len(report), 1)
        self.assertIn('good.pdf', str(report[0]))
        self.assertEqual(json.loads(self.outcome.read_text()),
                         {'schema': 1, 'category': 'institution_dependencies_deferred', 'deferred_sources': 1})
        self.assertEqual(list(holds), ['batches/' + 'b' * 32])
        self.assertEqual(holds['batches/' + 'b' * 32]['status'], 'dependency_hold')
        summary = json.loads((self.output/'mineru_attempts_summary.json').read_text())
        self.assertTrue(summary['ready_for_generation'])
        self.assertEqual(summary['before_dependency_holds']['failed'], 1)
        self.assertEqual(summary['provider_posts'], 0)

    def test_unknown_terminal_failure_remains_hard_failure_without_partial_release(self):
        self.provider.unknown = True
        code, downloads, holds = self.run_primary()
        self.assertEqual(code, 2)
        self.assertEqual(self.ledger.run_modes, [False])
        self.assertEqual((self.provider.posts, self.provider.uploads, downloads), (0, 0, 0))
        self.assertEqual(holds, {})
        self.assertFalse(list(self.output.rglob('source_mineru.md')))
        if self.outcome.exists():
            self.assertNotEqual(json.loads(self.outcome.read_text()).get('category'), 'institution_dependencies_deferred')

    def test_opted_in_fallback_records_exact_sources_without_creating_new_holds(self):
        inventory = self.root/'ocr-inventory.json'
        saved_tasks = {key: copy.deepcopy(value) for key, value in self.r2.objects.items()
                       if key.startswith(m.PREFIX + '/')}
        code, downloads, holds = self.run_primary('--institution-ocr-fallback',
                                                 '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, downloads, holds), (2, 1, {}))
        self.assertEqual(len(list(self.output.rglob('source_mineru.md'))), 1)
        self.assertTrue((self.output/'good'/'source_mineru.md').is_file())
        self.assertFalse((self.output/'bad'/'source_mineru.md').exists())
        self.assertEqual(json.loads(self.outcome.read_text()), {'schema': 1, 'category': 'mineru_unavailable'})
        result = json.loads(inventory.read_text())
        self.assertEqual(result, {'schema': 1, 'deferred_sources': 0, 'sources': [
            {key: binding[key] for key in ('source', 'sha256', 'size')}
            for binding in (self.ledger.bind(path, name) for path, name in sorted(self.sources))]})
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))
        self.assertEqual(saved_tasks, {key: value for key, value in self.r2.objects.items()
                                      if key.startswith(m.PREFIX + '/')})

    def test_healthy_member_of_incomplete_original_root_keeps_bound_mineru_source(self):
        # A healthy report in the same failed root may be staged as source only;
        # the complete-original publication gate remains false.
        good, bad = [self.ledger.bind(*source) for source in self.sources]
        key = 'batches/' + 'a'*32
        root, version = self.store.get(key)
        root['files'] = [good, bad]
        self.store.put(key, root, version)
        claim_key = 'sources/'+bad['id']; claim, version = self.store.get(claim_key)
        claim['batch_key'] = key; self.store.put(claim_key, claim, version)
        rows = [{'data_id': good['id'], 'state': 'done', 'full_zip_url': 'https://results.invalid/good'},
                {'data_id': bad['id'], 'state': 'failed', 'err_msg': 'unknown provider failure'}]
        inventory = self.root/'ocr-inventory.json'
        with patch.object(self.provider, 'poll', return_value=rows):
            code, downloads, holds = self.run_primary('--institution-ocr-fallback',
                                                     '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, downloads, holds), (2, 1, {}))
        self.assertTrue((self.output/'good'/'source_mineru.md').is_file())
        summary = json.loads((self.output/'mineru_attempts_summary.json').read_text())
        self.assertFalse(summary['ready_for_generation'])
        self.assertEqual((summary['completed'], summary['failed']), (1, 1))

    def test_partial_materialization_cache_binding_error_cannot_enable_ocr(self):
        from mineru_result_cache import ResultCacheError
        inventory = self.root/'ocr-inventory.json'
        with patch.object(primary, 'process_pdf', side_effect=ResultCacheError('cache_source_changed')):
            code, _, holds = self.run_primary('--institution-ocr-fallback',
                                             '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, holds), (2, {}))
        self.assertFalse(inventory.exists())
        self.assertFalse(self.outcome.exists())

    def completed_originals(self, batch_id, _token, _timeout):
        return [{'data_id': self.provider.items[batch_id]['id'], 'state': 'done',
                 'full_zip_url': 'https://results.invalid/' + batch_id}]

    def recover_ocr(self, inventory):
        import institution_ocr_fallback as ocr
        from test_institution_ocr_fallback import pages
        from types import SimpleNamespace
        def worker(command, **_kwargs):
            request = json.loads(Path(command[-1]).read_bytes())
            ocr.extract_source(Path(request['pdf']), Path(request['output']), request['binding'], reader=pages)
            return SimpleNamespace(returncode=0)
        bindings = {name: {key: self.ledger.bind(path, name)[key] for key in ('source', 'sha256', 'size')}
                    for path, name in self.sources}
        result = ocr.recover_batch(json.loads(inventory.read_bytes()), bindings,
                                   self.inputs, self.output, runner=worker)
        return result, bindings

    def test_expired_institution_result_uses_bound_original_ocr(self):
        self.check_expired_result()

    def test_expired_consulting_result_uses_bound_original_ocr(self):
        self.seed_sources('consulting')
        self.check_expired_result()

    def test_retired_consulting_credential_uses_ocr_without_polling_or_resubmitting(self):
        self.seed_sources('consulting')
        self.ledger.tokens = {m.token_fingerprint('replacement'): 'replacement'}
        inventory = self.root / 'ocr-inventory.json'
        before = copy.deepcopy(self.r2.objects)
        code, downloads, _ = self.run_primary('--institution-ocr-fallback',
            '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, downloads, self.provider.polls, self.provider.posts, self.provider.uploads),
                         (2, 0, {}, 0, 0))
        self.assertEqual(self.r2.objects, before)
        self.assertEqual(json.loads(self.outcome.read_bytes()), {'schema': 1, 'category': 'mineru_unavailable'})
        result, _ = self.recover_ocr(inventory)
        self.assertEqual((result['ocr_reports'], result['failed_reports']), (2, 0))

    def test_retired_institution_credential_preserves_other_mineru_results(self):
        key = 'batches/' + 'b' * 32
        batch, version = self.store.get(key)
        self.store.put(key, dict(batch, token_identity=m.token_fingerprint('retired')), version)
        inventory = self.root / 'ocr-inventory.json'
        records = [(i, path) for i, (path, _) in enumerate(self.sources, 1)]
        self.assertEqual(backlog.group_unsubmitted_sources(
            self.ledger, records, self.inputs, {}, 5, allow_ocr=True), [records])
        code, downloads, holds = self.run_primary('--institution-ocr-fallback',
            '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, downloads, holds), (2, 1, {}))
        self.assertEqual(set(self.provider.polls), {'good'})
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))
        result, _ = self.recover_ocr(inventory)
        self.assertEqual((result['ocr_reports'], result['reused_reports'], result['failed_reports']), (1, 1, 0))
        self.assertTrue((self.output/'good/source_mineru.md').is_file())
        self.assertTrue((self.output/'bad/source_ocr.md').is_file())

    def test_retired_key_never_overrides_bad_binding_ambiguous_task_replay_or_missing_opt_in(self):
        self.seed_sources('consulting')
        self.ledger.tokens = {m.token_fingerprint('replacement'): 'replacement'}
        inventory = self.root / 'ocr-inventory.json'
        key = 'batches/' + 'b' * 32
        batch, _ = self.store.get(key)
        other, _ = self.store.get('batches/' + 'a' * 32)
        for changes in ({'scope': 'institution'}, {'options': dict(batch['options'], ocr=False)},
                        {'token_identity': 'malformed'}, {'state': 'submitting'}, {'batch_id': ''},
                        {'recovery_parent': 'other'}, {'key_failover_parent': 'other'},
                        {'files': other['files']}, {'files': [dict(batch['files'][0], size=1)]},
                        {'auth_rejections': [{}]}, {}):
            with self.subTest(changes=changes):
                _, version = self.store.get(key)
                self.store.put(key, dict(batch, **changes), version)
                self.ledger.forbid_new_submissions = not changes
                code, downloads, _ = self.run_primary('--institution-ocr-fallback',
                    '--ocr-fallback-inventory-path', str(inventory))
                self.assertEqual((code, downloads), (2, 0))
                self.assertFalse(self.outcome.exists() or inventory.exists())
        self.ledger.forbid_new_submissions = False
        code, downloads, _ = self.run_primary('--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, downloads), (2, 0))
        self.assertFalse(self.outcome.exists() or inventory.exists())
        self.assertEqual((self.provider.polls, self.provider.posts, self.provider.uploads), ({}, 0, 0))

    def check_expired_result(self):
        import ssl
        import urllib.error
        import institution_ocr_fallback as ocr
        from consume_legacy_mineru import download_once
        from report_extraction_source import resolve_extraction_source

        def completed(*args):
            rows = self.completed_originals(*args)
            rows[0]['full_zip_url'] = 'https://cdn-mineru.openxlab.org.cn/pdf/' + args[0] + '.zip'
            return rows

        inventory = self.root / 'ocr-inventory.json'
        expired = ssl.SSLCertVerificationError()
        expired.verify_code = 10
        with (patch.object(self.provider, 'poll', side_effect=completed),
              patch('urllib.request.build_opener') as opener,
              patch('mineru_daily_result_transport._prepare_daily_authentication') as preflight):
            opener.return_value.open.side_effect = urllib.error.URLError(expired)
            code, downloads, holds = self.run_primary('--institution-ocr-fallback',
                '--ocr-fallback-inventory-path', str(inventory), download_effect=download_once)
        self.assertEqual((code, downloads, holds), (2, 1, {}))
        opener.return_value.open.assert_called_once()
        preflight.assert_not_called()
        self.assertEqual(json.loads(self.outcome.read_bytes()), {'schema': 1, 'category': 'mineru_unavailable'})
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))
        self.assertFalse(list(self.output.rglob('source_mineru.md')))
        result, bindings = self.recover_ocr(inventory)
        self.assertEqual((result['ocr_reports'], result['failed_reports']), (2, 0))
        for name, binding in bindings.items():
            directory = self.output / wrapper.slug(name)
            self.assertTrue(ocr.existing_source(directory, name, binding))
            self.assertEqual(resolve_extraction_source(directory).method, 'ocr')

    def test_other_consulting_download_failures_cannot_enable_ocr(self):
        from consume_legacy_mineru import NetworkStop, ResultHTTPError
        self.seed_sources('consulting')
        inventory = self.root / 'ocr-inventory.json'
        # The final expiry is on a different host, outside the official result origin.
        for error in (NetworkStop('network_stop'), NetworkStop('daily_cloud_context_required'),
                      ResultHTTPError(403), NetworkStop('tls_certificate_expired')):
            with self.subTest(error=error), patch.object(self.provider, 'poll', side_effect=self.completed_originals):
                code, downloads, _ = self.run_primary('--institution-ocr-fallback',
                    '--ocr-fallback-inventory-path', str(inventory), download_effect=error)
                self.assertEqual((code, downloads), (2, 1))
                self.assertFalse(inventory.exists())
                self.assertFalse(self.outcome.exists())

    def test_expired_segment_needs_opt_in_and_uses_whole_original_inventory(self):
        self.seed_sources('consulting')
        inventory = self.root / 'ocr-inventory.json'
        expired = primary.ResultCertificateExpired('tls_certificate_expired')
        for opted_in in (True, False):
            args = ('--institution-ocr-fallback', '--ocr-fallback-inventory-path', str(inventory)) if opted_in else ()
            with self.subTest(opted_in=opted_in), patch.object(primary, 'run_source_batch', side_effect=expired):
                code, downloads, _ = self.run_primary(*args)
                self.assertEqual((code, downloads), (2, 0))
                if opted_in:
                    self.assertEqual({item['source'] for item in json.loads(inventory.read_bytes())['sources']},
                                     {'good.pdf', 'bad.pdf'})
                    inventory.unlink()
                else:
                    self.assertFalse(inventory.exists())

    def test_metadata_only_rejection_mints_exact_opted_in_ocr_inventory(self):
        self.check_metadata_ocr('figure_metadata_invalid')

    def test_consulting_ambiguous_metadata_uses_bound_original_ocr(self):
        self.seed_sources('consulting')
        self.check_metadata_ocr('figure_metadata_ambiguous')

    def check_metadata_ocr(self, category):
        inventory = self.root / 'ocr-inventory.json'
        def reject_bad(_raw, assets, *_args, **_kwargs):
            if assets.parent.name == 'bad':
                raise primary.FigureSourceError(category)
            return []
        with patch.object(self.provider, 'poll', side_effect=self.completed_originals):
            code, downloads, holds = self.run_primary('--institution-ocr-fallback',
                '--ocr-fallback-inventory-path', str(inventory), figure_producer=reject_bad)
        self.assertEqual((code, downloads, holds), (2, 2, {}))
        self.assertEqual(json.loads(self.outcome.read_bytes()), {'schema': 1, 'category': 'mineru_unavailable'})
        self.assertEqual(len(json.loads(inventory.read_bytes())['sources']), 2)
        bad = self.output / 'bad'
        self.assertTrue((bad / 'source_mineru.md').exists())
        status = json.loads((bad / 'status.json').read_bytes())
        self.assertEqual(status['mineru_figure_failure_category'], category)
        self.assertEqual(status['original_pdf_sha256'], self.ledger.bind(*self.sources[1])['sha256'])
        self.assertTrue(status['error'])
        self.assertFalse(wrapper.is_already_converted(bad, chart_source_only=True))
        self.assertTrue((self.output / 'good' / 'source_mineru.md').is_file())
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))
        from report_extraction_source import resolve_extraction_source
        result, _ = self.recover_ocr(inventory)
        self.assertEqual((result['ocr_reports'], result['reused_reports'], result['failed_reports']), (1, 1, 0))
        self.assertEqual(resolve_extraction_source(bad).method, 'ocr')
        self.assertFalse((bad / 'source_mineru.md').exists())
        self.assertFalse((bad / 'mineru_raw').exists())
        self.assertEqual(wrapper.count_generated_report_dirs(self.output, chart_source_only=True), 2)

    def test_metadata_rejection_without_opt_in_and_integrity_failures_never_enable_ocr(self):
        inventory = self.root / 'ocr-inventory.json'
        for category, opted_in in [('figure_metadata_invalid', False),
                                   ('figure_source_binding_mismatch', True),
                                   ('figure_source_pixels_mismatch', True),
                                   ('figure_proof_invalid', True), ('figure_asset_mismatch', True)]:
            def reject(*_args, **_kwargs):
                raise primary.FigureSourceError(category)
            arguments = ('--institution-ocr-fallback', '--ocr-fallback-inventory-path', str(inventory)) if opted_in else ()
            with self.subTest(category=category, opted_in=opted_in), \
                    patch.object(self.provider, 'poll', side_effect=self.completed_originals):
                code, _downloads, holds = self.run_primary(*arguments, figure_producer=reject)
            self.assertEqual((code, holds), (2, {}))
            self.assertFalse(inventory.exists())
            self.assertFalse(self.outcome.exists())

    def test_metadata_and_provider_download_failures_allow_ocr_in_either_order(self):
        from consume_legacy_mineru import NetworkStop
        inventory = self.root / 'ocr-inventory.json'
        for categories in (['figure_metadata_invalid', 'network_stop'],
                           ['network_stop', 'figure_metadata_invalid'],
                           ['figure_source_binding_mismatch', 'network_stop']):
            errors = iter(NetworkStop(category) if category == 'network_stop'
                          else primary.FigureSourceError(category) for category in categories)
            def reject(*_args, **_kwargs):
                raise next(errors)
            with self.subTest(categories=categories), \
                    patch.object(self.provider, 'poll', side_effect=self.completed_originals):
                code, _downloads, holds = self.run_primary('--institution-ocr-fallback',
                    '--ocr-fallback-inventory-path', str(inventory), figure_producer=reject)
            self.assertEqual((code, holds), (2, {}))
            eligible = 'figure_source_binding_mismatch' not in categories
            self.assertEqual(inventory.exists(), eligible)
            self.assertEqual(self.outcome.exists(), eligible)
            if eligible:
                self.assertEqual(json.loads(self.outcome.read_bytes()),
                                 {'schema': 1, 'category': 'mineru_unavailable'})

    def test_partial_provider_download_error_leaves_source_for_ocr(self):
        from consume_legacy_mineru import NetworkStop
        inventory = self.root/'ocr-inventory.json'
        with patch.object(primary, 'process_pdf', side_effect=NetworkStop('network_stop')):
            code, _, holds = self.run_primary('--institution-ocr-fallback',
                                             '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, holds), (2, {}))
        self.assertTrue(inventory.exists())
        self.assertEqual(json.loads(self.outcome.read_text()), {'schema': 1, 'category': 'mineru_unavailable'})

    def test_partial_metadata_rejection_retains_exact_inventory_for_independent_ocr(self):
        inventory = self.root / 'ocr-inventory.json'
        def reject(*_args, **_kwargs):
            raise primary.FigureSourceError('figure_metadata_ambiguous')
        code, downloads, holds = self.run_primary('--institution-ocr-fallback',
            '--ocr-fallback-inventory-path', str(inventory), figure_producer=reject)
        self.assertEqual((code, downloads, holds), (2, 1, {}))
        self.assertEqual(json.loads(self.outcome.read_bytes()), {'schema': 1, 'category': 'mineru_unavailable'})
        self.assertEqual(len(json.loads(inventory.read_bytes())['sources']), 2)
        status = json.loads((self.output / 'good' / 'status.json').read_bytes())
        self.assertEqual(status['mineru_figure_failure_category'], 'figure_metadata_ambiguous')
        self.assertTrue(status['error'])
        import institution_ocr_fallback as ocr
        self.assertTrue(ocr.rejected_metadata_source(self.output / 'good', 'good.pdf',
                       self.ledger.bind(*self.sources[0])))
        summary = json.loads((self.output / 'mineru_attempts_summary.json').read_bytes())
        self.assertFalse(summary['ready_for_generation'])
        self.assertEqual((self.provider.posts, self.provider.uploads), (0, 0))

    def test_fallback_inventory_excludes_existing_dependency_holds(self):
        inventory = self.root/'ocr-inventory.json'
        eligible = [self.sources[0]]
        with patch.object(backlog, 'filter_sources', return_value=(eligible, 1)), \
                patch.object(primary, 'run_source_batch', side_effect=m.ProviderTransportError('get')):
            code, _, holds = self.run_primary('--institution-ocr-fallback',
                                             '--ocr-fallback-inventory-path', str(inventory))
        binding = self.ledger.bind(*eligible[0])
        self.assertEqual((code, holds), (2, {}))
        self.assertEqual(json.loads(inventory.read_text()), {'schema': 1, 'deferred_sources': 1,
            'sources': [{key: binding[key] for key in ('source', 'sha256', 'size')}]})

    def test_binding_failure_never_mints_provider_or_ocr_inventory(self):
        inventory = self.root/'ocr-inventory.json'
        inventory.write_text('{"schema":1,"sources":[]}')
        self.outcome.write_text('{"schema":1,"category":"mineru_unavailable"}')
        with patch.object(backlog, 'preserve_manifest_versions', side_effect=m.LedgerError('publication mismatch')):
            code, _, holds = self.run_primary('--institution-ocr-fallback',
                                             '--ocr-fallback-inventory-path', str(inventory))
        self.assertEqual((code, holds), (2, {}))
        self.assertFalse(inventory.exists())
        self.assertFalse(self.outcome.exists())
        self.assertEqual(self.provider.polls, {})

    def test_subset_knobs_reject_before_backlog_access_or_resume_acknowledgements(self):
        for option in (['--shard-index', '1'], ['--shard-count', '2'],
                       ['--max-reports-per-shard', '1'], ['--max-total-reports', '1'], ['--skip-existing', 'true']):
            argv = ['wrapper', '--input-dir', str(self.inputs), '--output-dir', str(self.output),
                    '--skip-existing', 'false', *option]
            with (self.subTest(option=option), patch.object(sys, 'argv', argv),
                  patch.dict(os.environ, {'INSTITUTION_DEPENDENCY_BACKLOG': '1'}),
                  patch.object(backlog, 'cli_ledger') as configure,
                  patch.object(backlog, 'resume') as resume,
                  self.assertRaisesRegex(ValueError, 'complete unsharded')):
                wrapper.main()
            configure.assert_not_called(); resume.assert_not_called()
            self.assertFalse((self.output/'institution-resume-context.json').exists())


if __name__ == '__main__':
    unittest.main()
