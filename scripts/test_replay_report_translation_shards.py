#!/usr/bin/env python3
"""A PDF-only replay preserves plan identity and never repeats successful members."""
import argparse
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import build_portal_translated_reports as builder
import replay_report_translation_shards as replay


def plan_fixture(count=21):
    reports = [{"global_index": index, "relative_dir": f"shard_{(index - 1) // 5}/report-{index}",
                "source_sha256": hashlib.sha256(str(index).encode()).hexdigest()} for index in range(1, count + 1)]
    plan = {"schema_version": 1, "date_folder": "260920", "source_count": count, "selected_count": count,
            "max_reports": "all", "reports_per_shard": 5, "shard_count": (count + 4) // 5, "reports": reports}
    plan["plan_sha256"] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    return plan


def completed_result(root, plan, index):
    date_root = root / "portal_translated_reports" / plan["date_folder"]
    reports = []
    for record in replay.shards.shard_records(plan, index):
        number = record["global_index"]
        directory = date_root / f"{number:02d}-report"
        directory.mkdir(parents=True)
        pdf = f"portal_translated_report_{number:02d}.pdf"
        (directory / pdf).write_bytes(b"%PDF-" + b"0" * 1100)
        (directory / "translated.md").write_text("完整测试译文", encoding="utf-8")
        status = {"global_index": number, "source_report_dir": "xhs_notes/dropbox/260920/" + record["relative_dir"], "pdf": pdf}
        (directory / "translation_status.json").write_text(json.dumps(status))
        reports.append({**status, "output_dir": str(directory), "pdf_path": str(directory / pdf)})
    summary = {"plan_sha256": plan["plan_sha256"], "successful_count": len(reports), "reports": reports, "failures": []}
    (date_root / f"translation_shard_{index}.json").write_text(json.dumps(summary))


class ReplayTests(unittest.TestCase):
    def setUp(self):
        self.plan = plan_fixture()
        self.run = {"id": 123, "path": replay.SOURCE_WORKFLOW, "head_branch": "main", "run_attempt": 1,
                    "head_repository": {"full_name": "example/repo"}, "status": "in_progress"}
        self.jobs = {"jobs": [{"name": "plan-portal-translated-reports", "status": "completed", "conclusion": "success"}] + [
            {"name": f"translate-report-shard ({index})", "status": "completed", "conclusion": "failure" if index in (0, 4) else "success"}
            for index in range(5)]}

    def validate(self, run=None, jobs=None, indices=None):
        return replay.validate_source(run or self.run, jobs or self.jobs, "example/repo", "123", [0, 4] if indices is None else indices)

    def test_completed_failed_matrix_can_replay_while_article_branch_is_running(self):
        matrix = self.validate()
        replay.validate_plan(self.plan, "260920", matrix, self.plan["plan_sha256"])
        self.assertEqual(set(matrix), set(range(5)))

    def test_success_active_cancelled_missing_and_unrequested_failed_shards_are_rejected(self):
        for mutate in ("active", "success", "cancelled", "missing", "partial-jobs"):
            with self.subTest(mutate=mutate):
                jobs = copy.deepcopy(self.jobs)
                if mutate == "active":
                    jobs["jobs"][1]["status"] = "in_progress"
                elif mutate in ("success", "cancelled"):
                    jobs["jobs"][1]["conclusion"] = mutate
                elif mutate == "missing":
                    jobs["jobs"].pop()
                else:
                    jobs["total_count"] = 999
                with self.assertRaises(ValueError):
                    self.validate(jobs=jobs)
        with self.assertRaises(ValueError):
            self.validate(indices=[4])
        with self.assertRaises(ValueError):
            self.validate(indices=[0, 1, 4])

    def test_other_sources_or_prior_attempts_cannot_target_original_slots(self):
        for key, value in (("path", "other.yml"), ("head_branch", "other"), ("id", 124), ("run_attempt", 2),
                           ("head_repository", {"full_name": "other/repository"})):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.validate(run={**self.run, key: value})

    def test_changed_plan_hash_date_or_dimensions_fail(self):
        for date, matrix, digest in (("260921", self.validate(), ""), ("260920", {0: {}}, ""),
                                     ("260920", self.validate(), "different")):
            with self.assertRaises(ValueError):
                replay.validate_plan(self.plan, date, matrix, digest)

    def test_requested_coordinates_are_exact(self):
        self.assertEqual(replay.coordinates("123", "260920", "4,0"), ("_private-workflow-handoff/xhs/123/260920", [0, 4]))
        for run, date, indices in (("../123", "260920", "4"), ("123", "260932", "4"),
                                   ("123", "260920", "0,0"), ("123", "260920", "[0,4]")):
            with self.assertRaises(ValueError):
                replay.coordinates(run, date, indices)

    def recovered_jobs(self):
        return {"jobs": self.jobs["jobs"] + [
            {"name": f"deliver-recovered-report-articles / {stage}", "status": "completed", "conclusion": "success"}
            for stage in ("generate", "deliver", "publish")]}

    def test_legacy_recovered_plan_uses_verified_recovery_instead_of_raw_shards(self):
        original = '_private-workflow-handoff/xhs/123/260920'
        recovered = '_private-workflow-handoff/xhs-recovery/123/260920/' + 'a' * 64 + '/articles'
        with patch.object(replay, 'list_keys', return_value=[recovered + '/shard_0.tar.gz', recovered + '/unrelated.json']) as listing:
            actual = replay.resolve_source_prefix(self.plan, original, self.run, self.recovered_jobs())
            self.assertEqual(actual, recovered)
            listing.assert_called_once_with('_private-workflow-handoff/xhs-recovery/123/260920')
            with self.assertRaisesRegex(ValueError, 'changed after recovery preparation'):
                replay.resolve_source_prefix(self.plan, original, self.run, self.recovered_jobs(), original)
        with patch.object(replay, 'list_keys') as listing:
            self.assertEqual(replay.resolve_source_prefix(self.plan, original, self.run, self.jobs), original)
            listing.assert_not_called()

    def test_recovery_is_not_selected_from_incomplete_jobs_or_ambiguous_archives(self):
        original = '_private-workflow-handoff/xhs/123/260920'
        recovered = '_private-workflow-handoff/xhs-recovery/123/260920/' + 'a' * 64 + '/articles'
        jobs = self.recovered_jobs()
        jobs['jobs'][-1]['conclusion'] = 'failure'
        with patch.object(replay, 'list_keys') as listing, self.assertRaisesRegex(ValueError, 'not completely verified'):
            replay.resolve_source_prefix(self.plan, original, self.run, jobs)
        listing.assert_not_called()
        for keys in ([], [recovered + '/shard_0.tar.gz', recovered.replace('a' * 64, 'b' * 64) + '/shard_0.tar.gz']):
            with patch.object(replay, 'list_keys', return_value=keys), self.assertRaisesRegex(ValueError, 'missing or ambiguous'):
                replay.resolve_source_prefix(self.plan, original, self.run, self.recovered_jobs())

    def test_bound_source_prefix_never_searches_and_must_match_original_run_and_jobs(self):
        original = '_private-workflow-handoff/xhs/123/260920'
        recovered = '_private-workflow-handoff/xhs-recovery/123/260920/' + 'a' * 64 + '/articles'
        plan = dict(self.plan, schema_version=3, source_prefix=recovered)
        with patch.object(replay, 'list_keys') as listing:
            self.assertEqual(replay.resolve_source_prefix(plan, original, self.run, self.recovered_jobs()), recovered)
            listing.assert_not_called()
            for run, jobs in ((dict(self.run, id=124), self.recovered_jobs()), (self.run, self.jobs)):
                with self.assertRaisesRegex(ValueError, 'original workflow outcome'):
                    replay.resolve_source_prefix(plan, original, run, jobs)

    def test_recovered_source_receipt_and_all_planned_hashes_are_validated(self):
        prefix = '_private-workflow-handoff/xhs-recovery/123/260920/' + 'a' * 64 + '/articles'
        run = dict(self.run, head_sha='c' * 40)
        receipt = {'source_kind': 'mineru-recovery', 'source_run_id': '123', 'source_execution_sha': 'c' * 40,
                   'source_handoff_run_id': '123', 'source_handoff_execution_sha': 'c' * 40}
        with tempfile.TemporaryDirectory() as temp:
            date_root = Path(temp) / '260920'
            root = date_root / 'shard_0'
            root.mkdir(parents=True)
            provenance = {'manifest_sha256': 'a' * 64,
                          'source_receipt_json': json.dumps({'manifest_sha256': 'a' * 64})}
            (root / 'source_provenance.json').write_text(json.dumps(provenance))
            with patch('recover_report_articles.validate_articles', return_value=receipt) as validate, \
                 patch.object(replay.shards, 'selected_reports') as selected:
                replay.validate_recovered_sources(self.plan, prefix, run, date_root)
                validate.assert_called_once_with(root, self.plan['source_count'], '260920')
                self.assertEqual([call.args[1] for call in selected.call_args_list], list(range(5)))
                selected.side_effect = ValueError('Source changed after planning')
                with self.assertRaisesRegex(ValueError, 'Source changed'):
                    replay.validate_recovered_sources(self.plan, prefix, run, date_root)
            for key, value in (('source_run_id', '124'), ('source_execution_sha', 'd' * 40),
                               ('source_handoff_run_id', '124'), ('source_handoff_execution_sha', 'd' * 40)):
                with patch('recover_report_articles.validate_articles', return_value={**receipt, key: value}), \
                     self.assertRaisesRegex(ValueError, 'original Daily identity'):
                    replay.validate_recovered_sources(self.plan, prefix, run, date_root)
            for mutation in ({'manifest_sha256': 'b' * 64},
                             {'source_receipt_json': json.dumps({'manifest_sha256': 'b' * 64})}):
                (root / 'source_provenance.json').write_text(json.dumps({**provenance, **mutation}))
                with patch('recover_report_articles.validate_articles', return_value=receipt), \
                     self.assertRaisesRegex(ValueError, 'original Daily identity'):
                    replay.validate_recovered_sources(self.plan, prefix, run, date_root)

    def reused_jobs(self):
        records = copy.deepcopy(self.jobs['jobs'])
        for index, (name, conclusion) in enumerate((
                ('push-xhs-notes-wechat-drafts', 'success'),
                ('deliver-recovered-report-articles / generate', 'success'),
                ('deliver-recovered-report-articles / deliver', 'skipped'),
                ('deliver-recovered-report-articles / publish', 'skipped')), 50):
            records.append({'id': index, 'name': name, 'status': 'completed', 'conclusion': conclusion,
                            'run_id': 123, 'head_sha': 'c' * 40, 'run_attempt': 1,
                            'steps': [{'name': 'Verify completed primary source reuse',
                                       'status': 'completed', 'conclusion': 'success'}] if name.endswith(' / generate') else []})
        return {'total_count': len(records), 'jobs': records}

    def test_completed_primary_prefix_requires_explicit_bound_plan_and_verified_reuse(self):
        prefix = '_private-workflow-handoff/xhs-complete/123/260920/' + 'a' * 64 + '/articles'
        original = '_private-workflow-handoff/xhs/123/260920'
        plan = dict(self.plan, schema_version=3, source_prefix=prefix)
        run = dict(self.run, head_sha='c' * 40)
        with patch.object(replay, 'list_keys') as listing:
            self.assertEqual(replay.resolve_source_prefix(plan, original, run, self.reused_jobs()), prefix)
            listing.assert_not_called()
            with self.assertRaisesRegex(ValueError, 'changed after recovery preparation'):
                replay.resolve_source_prefix(plan, original, run, self.reused_jobs(), original)
            for old in (self.plan, dict(plan, source_prefix=original),
                        dict(plan, source_prefix=prefix.replace('xhs-complete', 'xhs-recovery'))):
                with self.subTest(plan=old), self.assertRaisesRegex(ValueError, 'not completely verified'):
                    replay.resolve_source_prefix(old, original, run, self.reused_jobs())
            listing.assert_not_called()

    def test_reuse_marker_and_primary_job_identity_cannot_be_missing_changed_or_duplicated(self):
        prefix = '_private-workflow-handoff/xhs-complete/123/260920/' + 'a' * 64 + '/articles'
        plan = dict(self.plan, schema_version=3, source_prefix=prefix)
        run = dict(self.run, head_sha='c' * 40)
        for change in ('marker-missing', 'marker-failed', 'marker-duplicate', 'publisher-failed',
                       'stage-active', 'stage-success', 'wrong-run', 'wrong-sha', 'wrong-attempt', 'missing-stage'):
            jobs = self.reused_jobs()
            generated = jobs['jobs'][-3]
            if change == 'marker-missing': generated['steps'] = []
            if change == 'marker-failed': generated['steps'][0]['conclusion'] = 'skipped'
            if change == 'marker-duplicate': generated['steps'] *= 2
            if change == 'publisher-failed': jobs['jobs'][-4]['conclusion'] = 'failure'
            if change == 'stage-active': jobs['jobs'][-2]['status'] = 'in_progress'
            if change == 'stage-success': jobs['jobs'][-2]['conclusion'] = 'success'
            if change == 'wrong-run': generated['run_id'] = 124
            if change == 'wrong-sha': generated['head_sha'] = 'd' * 40
            if change == 'wrong-attempt': generated['run_attempt'] = 2
            if change == 'missing-stage': jobs['jobs'].pop()
            with self.subTest(change=change), self.assertRaises(ValueError):
                replay.resolve_source_prefix(plan, '_private-workflow-handoff/xhs/123/260920', run, jobs)

    def test_completed_primary_receipt_and_each_planned_extraction_are_required(self):
        prefix = '_private-workflow-handoff/xhs-complete/123/260920/' + 'a' * 64 + '/articles'
        run = dict(self.run, head_sha='c' * 40)
        with tempfile.TemporaryDirectory() as temporary:
            date_root = Path(temporary) / '260920'
            root = date_root / 'shard_0'
            with patch('reuse_completed_progressive_sources.validate_complete_handoff') as validate, patch.object(replay.shards, 'selected_reports') as selected, patch('recover_report_articles.validate_articles') as legacy:
                replay.validate_recovered_sources(self.plan, prefix, run, date_root)
                validate.assert_called_once_with(root, source_run_id='123', date_folder='260920',
                    manifest_sha256='a' * 64, expected_articles=self.plan['source_count'], source_sha='c' * 40)
                self.assertEqual([call.args[1] for call in selected.call_args_list], list(range(5)))
                legacy.assert_not_called()
                selected.side_effect = ValueError('Source changed after planning')
                with self.assertRaisesRegex(ValueError, 'Source changed'):
                    replay.validate_recovered_sources(self.plan, prefix, run, date_root)
            with patch('reuse_completed_progressive_sources.validate_complete_handoff', side_effect=ValueError('complete primary receipt mismatch')), patch.object(replay.shards, 'selected_reports') as selected:
                with self.assertRaisesRegex(ValueError, 'receipt mismatch'):
                    replay.validate_recovered_sources(self.plan, prefix, run, date_root)
                selected.assert_not_called()

    def test_completed_slot_reused_without_upload_and_global_index_21_preserved(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            completed_result(root, self.plan, 4)
            client = Mock()
            with patch.object(replay, "download_directory") as download, patch.object(replay, "upload_directory") as upload:
                self.assertTrue(replay.restore_completed_slot(self.plan, 4, "source/run/date", root, client=client, bucket="test"))
                download.assert_called_once_with("source/run/date/translated_4.tar.gz", root, client=client, bucket="test")
                upload.assert_not_called()
            self.assertTrue((root / "portal_translated_reports/260920/21-report/portal_translated_report_21.pdf").is_file())

    def test_only_missing_slots_are_optional_and_partial_slots_fail(self):
        client = Mock()
        for code in ("404", "NoSuchKey", "AccessDenied", "503"):
            error = RuntimeError(code)
            error.response = {"Error": {"Code": code}}
            client.head_object.side_effect = error
            if code in ("404", "NoSuchKey"):
                self.assertFalse(replay.restore_completed_slot(self.plan, 4, "prefix", Path("unused"), client=client, bucket="test"))
            else:
                with self.assertRaises(RuntimeError):
                    replay.restore_completed_slot(self.plan, 4, "prefix", Path("unused"), client=client, bucket="test")
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            completed_result(root, self.plan, 4)
            (root / "portal_translated_reports/260920/21-report/portal_translated_report_21.pdf").write_bytes(b"partial")
            with self.assertRaises(ValueError):
                replay.validate_result(self.plan, 4, root)

    def test_completed_bound_plan_slot_cannot_reuse_different_extraction(self):
        plan = copy.deepcopy(self.plan)
        plan['schema_version'] = 3
        plan['source_prefix'] = '_private-workflow-handoff/xhs/123/260920'
        for record in plan['reports']:
            record.update(source_method='mineru', source_markdown='source_mineru.md', source_provenance_sha256=None)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            completed_result(root, plan, 4)
            path = root / 'portal_translated_reports/260920/21-report/translation_status.json'
            status = json.loads(path.read_text())
            record = plan['reports'][-1]
            status.update({key: record[key] for key in ('source_method', 'source_markdown', 'source_sha256', 'source_provenance_sha256')})
            path.write_text(json.dumps(status))
            replay.validate_result(plan, 4, root)
            status['source_sha256'] = 'f' * 64
            path.write_text(json.dumps(status))
            with self.assertRaisesRegex(ValueError, 'extraction identity'):
                replay.validate_result(plan, 4, root)

    def test_exact_union_merges_21_reports_and_refuses_missing_member(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for index in range(5):
                completed_result(root / "shards" / f"shard_{index}", self.plan, index)
            summary = replay.shards.merge_shards(self.plan, root / "shards", root / "merged")
            self.assertEqual(summary["successful_count"], 21)
            self.assertEqual([report["global_index"] for report in summary["reports"]], list(range(1, 22)))
            (root / "shards/shard_4/portal_translated_reports/260920/21-report/portal_translated_report_21.pdf").unlink()
            with self.assertRaises(ValueError):
                replay.shards.merge_shards(self.plan, root / "shards", root / "incomplete")
            self.assertFalse((root / "incomplete").exists())

    def test_offline_only_rejects_paid_editorial_before_key_or_network_lookup(self):
        with patch.object(builder, "deepseek_api_keys_from_env") as keys, patch.object(builder, "request_with_key_fallback") as request:
            with self.assertRaisesRegex(RuntimeError, "Paid editorial calls are disabled"):
                builder.call_deepseek("prompt", argparse.Namespace(offline_only=True), "replay")
            keys.assert_not_called()
            request.assert_not_called()

    def test_skipped_daily_plan_preserves_the_original_requested_limit(self):
        from recovered_daily_translation_plan import original_limit
        daily = {'id': 123, 'head_sha': 'a' * 40}
        jobs = [{'name': name, 'id': index, 'run_id': 123, 'head_sha': daily['head_sha'],
                 'status': 'completed', 'conclusion': 'failure' if name == 'validate-report-delivery' else 'skipped'}
                for index, name in enumerate(('plan-portal-translated-reports', 'translate-report-shard',
                                              'build-portal-translated-reports', 'validate-report-delivery'), 1)]
        github = Mock()
        with patch('recovered_daily_translation_plan.attempt_jobs', return_value=jobs):
            for value in ('2', 'all'):
                github.raw.return_value = f'2026-12-03T00:00:00Z   TRANSLATION_COUNT: {value}\n'.encode()
                self.assertEqual(original_limit(github, daily), value)
            github.raw.return_value = b'2026-12-03T00:00:00Z   TRANSLATION_COUNT: 0\n'
            with self.assertRaisesRegex(ValueError, 'count'):
                original_limit(github, daily)
            jobs.append({**jobs[1], 'name': 'translate-report-shard (0)'})
            with self.assertRaisesRegex(ValueError, 'already ran'):
                original_limit(github, daily)

    def test_skipped_plan_uses_separate_slots_and_checks_its_frozen_hash(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = plan_fixture(2)
            plan.pop("plan_sha256")
            plan.update(schema_version=3, source_prefix='_private-workflow-handoff/xhs-recovery/123/260920/'
                        + 'a'*64 + '/articles', article_receipt_sha256='b'*64)
            for row in plan['reports']:
                row.update(source_method='mineru', source_markdown='source_mineru.md', source_provenance_sha256=None)
            plan['plan_sha256'] = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
            args = argparse.Namespace(source_run_id='123', date_folder='260920', failed_shards='', command='prepare',
                                      plan_sha256='', plan_dir=directory)
            with patch.dict(replay.os.environ, ARTICLE_RECOVERY_RUN_ID='456', GITHUB_REPOSITORY='example/repo'), \
                    patch('recovered_daily_translation_plan.plan_from_delivery', return_value=plan) as prepare, \
                    patch.object(replay, 'upload_directory') as upload, patch.object(replay, 'download_directory'):
                result = replay.replay_inputs(args)
                prepare.assert_called_once_with('example/repo', '123', '456', '260920')
                self.assertEqual(result.requested, [0])
                self.assertEqual(result.article_receipt, 'b'*64)
                upload.assert_called_once_with(directory, '_private-workflow-handoff/xhs/123/260920/article-recovery-456/translation-plan.tar.gz')
                args.command = 'merge'
                args.plan_sha256 = '0'*64
                with self.assertRaisesRegex(ValueError, 'changed'):
                    replay.replay_inputs(args)
                args.plan_sha256 = plan['plan_sha256']
                self.assertEqual(replay.replay_inputs(args).plan, plan)
                args.failed_shards = '0'
                with self.assertRaisesRegex(ValueError, 'Specify one'):
                    replay.replay_inputs(args)

    def test_workflow_has_no_wechat_or_source_regeneration_and_preserves_checkpoints(self):
        workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/replay-report-translation-shards.yml").read_text()
        self.assertIn("inputs.continue_replay_run_id && github.run_id || 'replay'", workflow)
        self.assertIn("report-pdf-writer-${{ needs.validate-plan.outputs.plan_sha256 }}-"
                      "${{ inputs.continue_replay_run_id && 'report' || 'shard' }}-${{ matrix.shard_index }}", workflow)
        self.assertIn("--offline-only", workflow)
        self.assertIn("--report-plan", workflow)
        self.assertIn("--translation-shard-index", workflow)
        self.assertIn("always() && steps.translation_checkpoint.outcome == 'success'", workflow)
        self.assertIn("needs: [validate-plan, replay-shard]", workflow)
        self.assertIn("steps.sources.outputs.complete != 'true'", workflow)
        for forbidden in ("secrets.DEEPSEEK", "push_portal_translated_to_wechat", "push_xhs_notes_to_wechat", "run_pdf_to_xhs", "delete-prefix", "--publish"):
            self.assertNotIn(forbidden, workflow)


if __name__ == "__main__":
    unittest.main()
