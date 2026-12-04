import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import export_available_report_pdfs as export
from test_replay_report_translation_shards import completed_result, plan_fixture


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.output = Path(temp.name) / "out"
        self.plan = plan_fixture(8)
        self.prefix = "_private-workflow-handoff/xhs/123/260920/article-recovery-456"
        self.available = {"translated_0.tar.gz", "by-report/6/translated_1.tar.gz", "by-report/8/translated_1.tar.gz"}
        self.corrupt = False
        for name, value in (("build_r2_client", lambda: self), ("r2_bucket", lambda: "test"),
                            ("download_directory", self.download)):
            mock = patch.object(export.replay, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def head_object(self, *, Bucket, Key):
        self.assertTrue(Key.startswith(self.prefix + "/"))
        if Key.removeprefix(self.prefix + "/") not in self.available:
            error = FileNotFoundError(Key)
            error.response = {"Error": {"Code": "NoSuchKey"}}
            raise error

    def download(self, key, destination, **kwargs):
        if key == self.prefix + "/translation-plan.tar.gz":
            export.shards.write_json(destination / "plan.json", self.plan)
            return
        index = int(key.split("translated_")[1].split(".")[0])
        completed_result(destination, self.plan, index)
        directory = destination / "portal_translated_reports" / "260920"
        path = directory / f"translation_shard_{index}.json"
        summary = json.loads(path.read_text())
        if "/by-report/" in key:
            number = int(key.split("/")[-2])
            summary["reports"] = [row for row in summary["reports"] if row["global_index"] == number]
            summary["successful_count"] = 1
            export.shards.write_json(path, summary)
        for row in summary["reports"]:
            folder = Path(row["output_dir"])
            receipt = folder / "translation_status.json"
            status = json.loads(receipt.read_text())
            status.update(title="测试/标题: 访谈?", untranslated_unit_count=1, translation_fallbacks=["原文"],
                          translated_pdf_sha256=export.shards.digest(folder / status["pdf"]))
            if self.corrupt and row["global_index"] == 8:
                status["translated_pdf_sha256"] = "0" * 64
            export.shards.write_json(receipt, status)

    def run_export(self, digest=None):
        return export.export("123", "260920", "456", digest or self.plan["plan_sha256"], self.output)

    def test_mixed_slots_skip_missing_and_export_only_verified_pdfs(self):
        snapshot = self.run_export()
        self.assertEqual(json.loads((self.output / "snapshot.json").read_text()), snapshot)
        self.assertEqual(snapshot["missing"], [7])
        self.assertEqual([row["global_index"] for row in snapshot["reports"]], [1, 2, 3, 4, 5, 6, 8])
        self.assertEqual(len(list(self.output.iterdir())), 8)
        for row in snapshot["reports"]:
            self.assertEqual(row["filename"], f"{row['global_index']:02d}-测试 标题 访谈.pdf")
            self.assertEqual(row["untranslated_unit_count"], 1)
            self.assertEqual(row["sha256"], hashlib.sha256((self.output / row["filename"]).read_bytes()).hexdigest())
        with self.assertRaises(FileExistsError):
            self.run_export()

    def test_wrong_plan_or_corrupt_slot_leaves_no_partial_export(self):
        with self.assertRaisesRegex(ValueError, "plan checksum"):
            self.run_export("0" * 64)
        self.corrupt = True
        with self.assertRaisesRegex(ValueError, "checksum for report 8"):
            self.run_export()
        self.assertFalse(self.output.exists())


if __name__ == "__main__":
    unittest.main()
