import subprocess
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import pdf_cloud_worker as cloud


class CloudWorkerTests(unittest.TestCase):
    def drive(self, statuses, checkpoint):
        with patch.object(cloud.subprocess, 'Popen') as start:
            start.return_value.__enter__.return_value.wait.side_effect = statuses
            cloud.translate(['worker'], checkpoint)

    def test_periodic_saves_are_distinct_from_final_success(self):
        writes = []
        self.drive([subprocess.TimeoutExpired('worker', 900), 0], writes.append)
        self.assertEqual(writes, ['save', 'finish'])

    def test_failure_keeps_progress_and_never_marks_complete(self):
        writes = []
        with self.assertRaises(RuntimeError):
            self.drive([1], writes.append)
        self.assertEqual(writes, ['save'])
        with self.assertRaises(OSError):
            self.drive([0], Mock(side_effect=OSError()))

    def test_merge_only_parts_for_current_report_or_group(self):
        plan = dict(shard_count=2, reports_per_shard=2, reports=[dict(global_index=i) for i in range(1,5)])
        with patch.object(cloud.shards, 'load_plan', return_value=plan), patch.object(cloud.subprocess, 'run') as run:
            cloud.merge(Path('plan'), Path('cache'), {'1': 2, '2': 3, '4': 4}, 0, 2)
            self.assertEqual(run.call_args.args[0][-4:], ['--report', '2', '--parts', '3'])
            self.assertEqual(run.call_count, 1)
            run.reset_mock()
            cloud.merge(Path('plan'), Path('cache'), {'1': 2, '2': 3, '4': 4}, 0)
            self.assertEqual(run.call_count, 2)

    def test_daily_and_replay_require_finished_parts_before_render(self):
        workflows = Path(__file__).resolve().parents[1] / '.github/workflows'
        for name in ('dropbox-latest-pdf-to-xhs-sharded', 'replay-report-translation-shards'):
            text = (workflows / (name + '.yml')).read_text()
            self.assertIn('uses: ./.github/actions/pdf-prefill', text)
            self.assertIn("needs.prefill-pdf.result == 'success'", text)
            self.assertIn("outputs.prefill_counts == '{}'", text)
            self.assertLess(text.index('pdf_cloud_worker.py merge'), text.index('private_translation_checkpoint.py render'))
