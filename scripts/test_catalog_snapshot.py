"""In-memory storage and input fixtures, including the first publication."""
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import catalog_snapshot as snapshot
from build_bank_report_catalog import source_root


class MemoryStore:
    class exceptions:
        class NoSuchKey(Exception):
            pass

    def __init__(self):
        self.data = {}

    def put_object(self, *, Bucket, Key, Body, **kwargs):
        if kwargs.get("CacheControl") != "private, no-store":
            raise AssertionError
        self.data[Key] = Body

    def get_object(self, *, Bucket, Key):
        if Key not in self.data:
            raise self.exceptions.NoSuchKey
        return {"Body": io.BytesIO(self.data[Key])}


def partition(root, label):
    folder = root / label
    folder.mkdir(parents=True)
    (folder / "A.txt").write_text("【fixture】\n", encoding="utf-8")
    info = {"dropbox_root": "/fixture", "banks": {"A": {"report_count": 1}}, "date_order": [label]}
    (folder / "summary.json").write_text(json.dumps(info), encoding="utf-8")
    return folder


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.source = partition(self.root.parent / "source", "250104")
        self.store = MemoryStore()

    def send(self):
        snapshot.publish(self.store, "fixture", self.source, self.root)

    def test_seed_and_restore(self):
        for label in ("250101", "250102", "250103"):
            partition(self.root, label)
        self.assertEqual(snapshot.restore(self.store, "fixture", self.root), "bootstrap")
        self.send()
        self.send()
        self.assertEqual(len(self.store.data), 5)
        self.assertNotIn(b"/fixture", b"".join(self.store.data.values()))
        self.assertEqual(snapshot.restore(self.store, "fixture", self.root), "verified")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["250102", "250103", "250104"])
        self.assertEqual(snapshot.read_folder(self.root / "250104"), snapshot.read_folder(self.source))

    def test_missing_store_and_source_fail_closed(self):
        with self.assertRaises(ValueError):
            snapshot.restore(self.store, "fixture", self.root)

    def test_missing_files_rejected(self):
        (self.source / "A.txt").unlink()
        with self.assertRaises(ValueError):
            self.send()
        self.assertFalse(self.store.data)

    def test_symlink_rejected(self):
        (self.source / "link").symlink_to(self.source / "A.txt")
        with self.assertRaises(ValueError):
            self.send()

    def test_regression_rejected(self):
        self.send()
        prior = self.store.data[snapshot.CURRENT]
        self.source = partition(self.source.parent, "250103")
        with self.assertRaises(ValueError):
            self.send()
        self.assertEqual(prior, self.store.data[snapshot.CURRENT])

    def test_corrupted_upload_detected(self):
        original = self.store.put_object

        def damage(**args):
            args["Body"] = b"bad"
            original(**args)

        self.store.put_object = damage
        with self.assertRaises(ValueError):
            self.send()
        self.assertNotIn(snapshot.CURRENT, self.store.data)

    def test_untrusted_manifest_rejected(self):
        self.send()
        data = json.loads(self.store.data[snapshot.CURRENT])
        files = data["250104"]
        files["../A.txt"] = files.pop("A.txt")
        files["summary.json"] = files["summary.json"].replace('"A"', '"../A"')
        self.store.data[snapshot.CURRENT] = json.dumps(data).encode()
        with self.assertRaises(ValueError):
            snapshot.restore(self.store, "fixture", self.root)
        self.assertFalse(self.root.exists())

    def test_invalid_dates(self):
        for label in ("", "25010", "250230", "..", "../250101"):
            with self.assertRaises(ValueError):
                snapshot.day(label)

    @patch.dict(os.environ, {"STAGING_CAPACITY_POLICY": '{"root":"/fixture"}'}, clear=True)
    def test_directory_must_be_explicit_or_configured(self):
        self.assertEqual(source_root(""), "/fixture")
        self.assertEqual(source_root("/other/"), "/other")
        for value in ("/", "/../other", "relative", "/a//b", "/a\nb"):
            with self.assertRaises(ValueError):
                source_root(value)


if __name__ == "__main__":
    unittest.main()
