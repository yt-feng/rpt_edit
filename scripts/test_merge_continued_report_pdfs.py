import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import merge_continued_report_pdfs as merge
from test_replay_report_translation_shards import completed_result, plan_fixture


class ContinuedMergeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name)
        self.plan = plan_fixture(7)
        self.missing = {"base/translated_1.tar.gz"}
        self.corrupt = False
        self.keys = []
        for name, value in (
            ("build_r2_client", lambda: self),
            ("r2_bucket", lambda: "test"),
            ("download_directory", self.download),
        ):
            patcher = patch.object(merge.replay, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def head_object(self, *, Bucket, Key):
        self.keys.append(Key)
        if Key in self.missing:
            error = FileNotFoundError(Key)
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error

    def download(self, key, destination, **kwargs):
        index = int(key.split("translated_")[1].split(".")[0])
        completed_result(destination, self.plan, index)
        if "/by-report/" in key:
            number = int(key.split("/")[-2])
            path = destination / "portal_translated_reports" / self.plan["date_folder"] / f"translation_shard_{index}.json"
            summary = json.loads(path.read_text())
            wanted = 7 if self.corrupt else number
            summary["reports"] = [r for r in summary["reports"] if r["global_index"] == wanted]
            summary["successful_count"] = 1
            path.write_text(json.dumps(summary))
            log = destination / "translation_shard_logs" / f"shard_{index}.log"
            log.parent.mkdir()
            log.write_text(f"continued {number}")

    def test_mixed_packages_preserve_order_logs_and_original_plan(self):
        summary = merge.merge_available(self.plan, "base", self.output)
        self.assertEqual(summary["plan_sha256"], self.plan["plan_sha256"])
        self.assertEqual([r["global_index"] for r in summary["reports"]], list(range(1, 8)))
        for report in summary["reports"]:
            self.assertTrue((self.output / report["pdf_path"]).is_file())
        self.assertEqual(len(self.keys), 4)
        log = (self.output / "portal_translated_reports_progress.log").read_text()
        self.assertLess(log.index("continued 6"), log.index("continued 7"))

    def test_missing_last_report_preserves_previous_output(self):
        self.missing.add("base/by-report/7/translated_1.tar.gz")
        old = self.output / "portal_translated_reports" / self.plan["date_folder"] / "translation_summary.json"
        old.parent.mkdir(parents=True)
        old.write_text("previous")
        self.assertIsNone(merge.merge_available(self.plan, "base", self.output))
        self.assertEqual(old.read_text(), "previous")

    def test_wrong_report_is_an_error_even_when_another_slot_is_missing(self):
        self.corrupt = True
        self.missing.add("base/by-report/7/translated_1.tar.gz")
        with self.assertRaises(ValueError):
            merge.merge_available(self.plan, "base", self.output)
        self.assertFalse((self.output / "portal_translated_reports").exists())


if __name__ == "__main__":
    unittest.main()
