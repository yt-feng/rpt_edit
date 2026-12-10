import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from private_workflow_handoff import create_archive, extract_archive
from wechat_flash_handoff import MARKER, RECEIPT, transfer
from wechat_flash_receipt import FORMAT, MODEL


class FlashHandoffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = self.root / "source"
        self.dest = self.root / "download"
        self.article = self.source / "01"
        (self.article / "assets").mkdir(parents=True)
        (self.dest / "01").mkdir(parents=True)
        raw = b"exact exhibit bytes"
        checksum = hashlib.sha256(raw).hexdigest()
        self.rel = Path("assets", f"flash_{checksum}.png")
        (self.article / self.rel).write_bytes(raw)
        md = "# Headline\n\nprivate article\n\n[[FIG1]]"
        self.receipt = {
            "markdown": md, "title": "Headline", "markdown_sha256": hashlib.sha256(md.encode()).hexdigest(),
            "source_id": "a" * 64, "source_text_sha256": "b" * 64, "format": FORMAT, "model": MODEL,
            "figures": [{"token": "[[FIG1]]", "path": self.rel.as_posix(), "source_sha256": checksum}],
        }
        (self.article / RECEIPT).write_text(json.dumps(self.receipt))

    def test_public_marker_restores_exact_private_receipt_and_exhibit(self):
        archive = self.root / "archive.tgz"
        with patch("wechat_flash_handoff.upload_directory", side_effect=lambda p, k, **opts: create_archive(p, archive)) as upload:
            transfer(self.source, "save")
        marker = (self.source / MARKER).read_text()
        self.assertRegex(marker, r"^[a-f0-9]{64}\n$")
        self.assertIn(marker.strip(), upload.call_args.args[1])
        shutil.copyfile(self.source / MARKER, self.dest / MARKER)
        with patch("wechat_flash_handoff.download_directory", side_effect=lambda k, d, **opts: extract_archive(archive, d)) as download:
            transfer(self.dest, "restore")
        self.assertEqual(upload.call_args.args[1], download.call_args.args[0])
        self.assertEqual((self.article / RECEIPT).read_bytes(), (self.dest / "01" / RECEIPT).read_bytes())
        self.assertEqual((self.article / self.rel).read_bytes(), (self.dest / "01" / self.rel).read_bytes())

    def test_invalid_figure_and_unbound_artifact_are_rejected(self):
        (self.article / self.rel).write_bytes(b"changed content")
        with patch("wechat_flash_handoff.upload_directory") as upload, self.assertRaisesRegex(ValueError, "figure differs"):
            transfer(self.source, "save")
        upload.assert_not_called()
        (self.dest / MARKER).write_text("../unbound")
        with patch("wechat_flash_handoff.download_directory") as download, self.assertRaisesRegex(ValueError, "checksum"):
            transfer(self.dest, "restore")
        download.assert_not_called()

    def test_legacy_public_artifact_ignores_leftover_self_hosted_receipt(self):
        stale = self.dest / "01" / RECEIPT
        stale.write_text("{}")
        with patch("wechat_flash_handoff.download_directory") as download:
            transfer(self.dest, "restore")
        self.assertFalse(stale.exists())
        download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
