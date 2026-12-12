"""Exercise the private part cache CLI without a network or model."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

import pdf_part_cache as cache


class StorageError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class PartCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.directory = self.root / "local"
        self.directory.mkdir()
        self.remote = self.root / "remote"
        self.output = self.root / "output"
        self.plan_path = self.root / "plan.json"
        self.plan = dict(schema_version=1, date_folder="261202", reports_per_shard=1,
                         shard_count=2, selected_count=2, reports=[
                             dict(global_index=i, relative_dir=f"shard_0/report{i}", source_sha256=str(i)*64)
                             for i in (1, 2)])
        self.plan["plan_sha256"] = hashlib.sha256(json.dumps(self.plan, sort_keys=True).encode()).hexdigest()
        self.plan_path.write_text(json.dumps(self.plan))
        for mock in (patch.dict(os.environ, GITHUB_OUTPUT=str(self.output)),
                     patch.object(cache, "upload_directory", self.upload),
                     patch.object(cache, "download_directory", self.download),
                     patch("private_translation_checkpoint.download_directory", self.download)):
            mock.start()
            self.addCleanup(mock.stop)
        self.memo = Path("hymt/aa") / ("a"*64 + ".json")
        self.retained = Path("hymt/retained-lines") / ("b"*64) / "19.json"

    def upload(self, source, key):
        target = self.remote / key
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(source, target)

    def download(self, key, target):
        if not (self.remote / key).exists():
            raise StorageError("NoSuchKey")
        shutil.copytree(self.remote / key, target)

    def cli(self, action, part=None, *extra):
        args = [action, "--report", "1", "--parts", "2", "--directory", str(self.directory),
                "--plan", str(self.plan_path), *extra]
        if part is not None:
            args += ["--part", str(part)]
        cache.main(args)

    def write(self, path, value):
        path = self.directory / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(dict(value=value)))

    def test_resume_then_finish_and_merge_preserves_existing_and_deduplicates(self):
        self.cli("restore", 0)
        self.write(self.memo, 1)
        self.write("editorial/other.json", 0)
        self.cli("save", 0)
        shutil.rmtree(self.directory)
        self.cli("restore", 0)
        self.assertTrue((self.directory / self.memo).exists())
        self.assertFalse((self.directory / "editorial").exists())
        self.cli("finish", 0)
        self.cli("restore", 0)
        self.assertEqual(self.output.read_text().splitlines(), ["complete=false", "complete=false", "complete=true"])
        self.write(self.memo, 2)
        self.write(self.retained, 3)
        self.cli("finish", 1)
        shutil.rmtree(self.directory)
        self.write(self.retained, 4)
        self.cli("merge")
        self.cli("merge")
        self.assertEqual(json.loads((self.directory / self.memo).read_text()), {"value": 1})
        self.assertEqual(json.loads((self.directory / self.retained).read_text()), {"value": 4})

    def test_missing_partial_or_corrupt_later_part_never_installs_first(self):
        self.write(self.memo, 1)
        self.cli("finish", 0)
        shutil.rmtree(self.directory / "hymt")
        with self.assertRaises(StorageError):
            self.cli("merge")
        self.cli("save", 1)
        with self.assertRaisesRegex(ValueError, "only a checkpoint"):
            self.cli("merge")
        self.assertFalse((self.directory / self.memo).exists())
        self.cli("finish", 1)  # An empty slice can still finish.
        part = self.remote / cache.part_key(self.plan, 1, 2, 0)
        (part / self.memo).write_text("{}")
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.cli("merge")
        self.assertFalse((self.directory / self.memo).exists())

    def test_coordinates_and_plan_digest_are_bound(self):
        key = cache.part_key(self.plan, 1, 2, 0)
        self.assertTrue(key.startswith("_workflow-cache/"))
        self.assertIn(self.plan["plan_sha256"], key)
        for args in ((2, 2, 0), (1, 3, 0), (1, 2, 1)):
            self.assertNotEqual(cache.part_key(self.plan, *args), key)
        for args in ((0, 2, 0), (3, 2, 0), (1, 2, 2), (1, 2, -1)):
            with self.assertRaises(ValueError):
                cache.part_key(self.plan, *args)
        self.cli("finish", 0)
        self.upload(self.remote / key, cache.part_key(self.plan, 1, 2, 1))
        with self.assertRaisesRegex(ValueError, "receipt"):
            self.cli("merge")
        self.plan["date_folder"] = "261201"
        self.plan_path.write_text(json.dumps(self.plan))
        with self.assertRaisesRegex(ValueError, "checksum"):
            self.cli("restore", 0)

    def test_nonobject_receipts_are_invalid_instead_of_complete(self):
        self.cli("finish", 0)
        receipt = self.remote / cache.part_key(self.plan, 1, 2, 0) / "receipt.json"
        for payload in ("[]", "null"):
            receipt.write_text(payload)
            with self.assertRaisesRegex(ValueError, "receipt"):
                self.cli("restore", 0)

    def test_optional_seed_is_read_only_and_supplements_part(self):
        self.cli("restore", 0, "--seed-scope", "original")
        self.write(self.memo, 1)
        self.write(self.retained, 2)
        self.write("editorial/private.json", 3)
        key = cache.checkpoint_key("original", "261202")
        self.upload(self.directory, key)
        shutil.rmtree(self.directory)
        self.write(self.memo, 4)
        self.cli("save", 0)
        shutil.rmtree(self.directory)
        self.cli("restore", 0, "--seed-scope", "original")
        self.assertEqual(json.loads((self.directory / self.memo).read_text()), {"value": 4})
        self.assertTrue((self.directory / self.retained).is_file())
        self.assertFalse((self.directory / "editorial").exists())
        self.assertEqual(json.loads((self.remote / key / self.memo).read_text()), {"value": 1})

    def test_ocr_snapshot_excludes_other_extraction_namespaces(self):
        identity = dict(source_method="ocr", source_markdown="source_ocr.md",
                        source_sha256="1"*64, source_provenance_sha256="2"*64)
        namespace = "ocr-" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        root = cache.memo_root(identity)
        self.assertEqual(root, Path(namespace) / "hymt")
        self.write(self.memo, 1)
        self.write(Path(namespace) / self.memo, 2)
        self.write(Path("ocr-" + "f"*64) / self.memo, 3)
        cache.save(self.directory, root, "snapshot", True)
        files = json.loads((self.remote / "snapshot/receipt.json").read_text())["files"]
        self.assertEqual(list(files), [(Path(namespace) / self.memo).as_posix()])

    def test_storage_errors_propagate(self):
        with patch.object(cache, "download_directory", side_effect=StorageError("AccessDenied")):
            with self.assertRaises(StorageError):
                self.cli("restore", 0)
        with patch("private_translation_checkpoint.download_directory", side_effect=TimeoutError):
            with self.assertRaises(TimeoutError):
                self.cli("restore", 0, "--seed-scope", "original")


if __name__ == "__main__":
    unittest.main()
