"""Selection tests use synthetic sources and no model or network."""

from datetime import date
import hashlib, json, tempfile, unittest
from pathlib import Path
from unittest.mock import Mock, patch
import reading_proof_daily as daily


class DailyProof(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.today = date(2026, 12, 9)
        self.client = Mock()
        self.pages = self.client.get_paginator.return_value.paginate

    def report(self, root, name):
        root.mkdir(parents=True)
        (root / "status.json").write_text(
            json.dumps(dict(source_pdf=name, wechat_title="Do not use this headline"))
        )
        (root / "source_mineru.md").write_text("original research " * 900)
        (root / "wechat_article.md").write_text("Do not reuse this copy")

    def test_fresh_source_is_staged_without_editorial_copy(self):
        row = dict(
            Key="_workflow-cache/report-generation/v1/261208/shard_7/"
            + "a" * 64
            + ".tar.gz",
            Size=123,
        )
        self.pages.side_effect = [[], [dict(Contents=[row])]]

        def populate(key, dest, **kw):
            self.report(
                dest / "a",
                "Morgan Stanley-Semiconductor Capital Equipment-Do we need cuts.pdf",
            )
            self.report(dest / "b", "Goldman Sachs-Metals Outlook.pdf")

        def load(root):
            return (root / "source_mineru.md").read_text(), [1, 2, 3]

        with patch.object(
            daily.store, "download_directory", side_effect=populate
        ), patch.object(daily.mineru, "load", side_effect=load):
            daily.select(self.root, self.today, self.client, "test")
        dest = self.root / "reading-input"
        self.assertEqual([x.name for x in dest.iterdir()], ["source_mineru.md"])
        meta = json.loads((self.root / "reading-meta.json").read_text())
        self.assertEqual(meta["institution"], "高盛")
        self.assertEqual(meta["source_day"], "261208")
        self.assertEqual(
            meta["source_sha256"],
            hashlib.sha256((dest / "source_mineru.md").read_bytes()).hexdigest(),
        )
        self.assertNotIn("Do not use", str(meta))

    def test_exact_replay_skips_other_sources_and_dates(self):
        right = b"exact report " * 1600
        digest = hashlib.sha256(right).hexdigest()
        row = {
            "Key": "_workflow-cache/report-generation/v1/261208/shard_0/"
            + "a" * 64
            + ".tar.gz",
            "Size": 2048,
        }
        self.pages.return_value = [{"Contents": [row]}]

        def populate(key, dest, **kw):
            self.report(dest / "first", "Goldman Sachs-Equity Outlook.pdf")
            self.report(dest / "second", "Citi-Metals.pdf")
            (dest / "second/source_mineru.md").write_bytes(right)

        with patch.object(
            daily.store, "download_directory", side_effect=populate
        ), patch.object(daily.mineru, "load", return_value=(right.decode(), [1, 2, 3])):
            daily.select(self.root, self.today, self.client, "test", "261208/" + digest)
            self.assertEqual(
                (self.root / "reading-input/source_mineru.md").read_bytes(), right
            )
            with self.assertRaisesRegex(ValueError, "No recent eligible input"):
                daily.select(
                    self.root, self.today, self.client, "test", "261208/" + "b" * 64
                )
        self.assertFalse((self.root / "reading-meta.json").exists())
        self.assertEqual(self.pages.call_count, 2)
        self.assertTrue(
            all(
                call.kwargs["Prefix"].endswith("261208/")
                for call in self.pages.call_args_list
            )
        )

    def test_no_reuse_when_cache_empty(self):
        self.report(self.root / "reading-input", "old.pdf")
        (self.root / "reading-meta.json").write_text("{}")
        self.pages.return_value = []
        with self.assertRaises(ValueError):
            daily.select(self.root, self.today, self.client, "test")
        self.assertFalse((self.root / "reading-input").exists())
        self.assertFalse((self.root / "reading-meta.json").exists())

    def test_not_enough_exhibits(self):
        root = self.root / "source"
        self.report(root, "Citi-Equity Strategy.pdf")
        with patch.object(daily.mineru, "load", return_value=("x" * 10000, [1, 2])):
            self.assertIsNone(
                daily.inspect(root / "source_mineru.md", self.today, "261209")
            )
