#!/usr/bin/env python3
"""Offline tests for the daily commentary delivery contract."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, mock_open, patch
from urllib.parse import quote

import requests

import deliver_daily_commentary as delivery

DAY = "2026-12-12"
FOLDER = [DAY, delivery.CATEGORY]
BASE = "https://dav.example.test/dav/"
DIRECTORY = "/dav/Ops/" + DAY + "/" + quote(delivery.CATEGORY) + "/"
NAME = DAY + "_机构_主题.mp4"


def listing(*files: tuple[str, int | str]) -> Mock:
    entries = []
    for name, size in (("", 0), *files):
        collection = "" if name else "<d:collection/>"
        entries.append(f"""
          <d:response><d:href>{DIRECTORY}{quote(name)}</d:href>
          <d:propstat><d:prop><d:resourcetype>{collection}</d:resourcetype>
          <d:getcontentlength>{size}</d:getcontentlength></d:prop>
          <d:status>HTTP/1.1 200 OK</d:status></d:propstat></d:response>""")
    return Mock(status_code=207, content=(
        '<d:multistatus xmlns:d="DAV:">' + "".join(entries) + "</d:multistatus>"
    ).encode())


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.target = delivery.WebDavTarget(BASE, "test", "test", "Ops")
        self.target.session = Mock()
        self.request = self.target.session.request
        self.target.ensure_collection = Mock()
        self.target.upload = Mock()
        self.target.has_same_size = Mock(return_value=True)
        self.video = Mock(spec=Path)
        self.video.stat.return_value.st_size = 123

    def test_file_name(self):
        fields = dict(title="Original", title_zh="主：题 /?*", institution="机\n构")
        self.assertEqual(delivery.file_name(DAY, fields), DAY + "_机 构_主 题.mp4")
        fields["title_zh"] = ""
        self.assertTrue(delivery.file_name(DAY, fields).endswith("_Original.mp4"))
        fields["title"] = "长标题" * 100
        self.assertLess(len(delivery.file_name(DAY, fields).encode()), 220)

    def test_percentages_survive_filename_and_webdav_round_trip(self):
        expected = DAY + "_机构_股价下跌35％后为何上调评级.mp4"
        for unit in ("%", "％", " %"):
            name = delivery.file_name(DAY, dict(institution="机构", title_zh=f"股价下跌35{unit}后为何上调评级"))
            self.assertEqual(name, expected)
            self.assertTrue(self.target.url([name]).endswith(quote(expected)))
            self.request.return_value = listing((name, 321))
            self.assertEqual(delivery.current(self.target, FOLDER), (expected, 321))
        fields = dict(institution="机构", title_zh="增速由3.5%降到2% / 分组%")
        self.assertEqual(delivery.file_name(DAY, fields), DAY + "_机构_增速由3.5％降到2％ 分组.mp4")

    def test_listing_is_scoped_and_ignores_incomplete_objects(self):
        self.request.side_effect = [Mock(status_code=404), listing(("work.upload", 123)),
                                    listing(("file.MP4", 21), ("tmp", 13))]
        self.assertIsNone(delivery.current(self.target, FOLDER))
        self.assertIsNone(delivery.current(self.target, FOLDER))
        self.assertEqual(delivery.current(self.target, FOLDER), ("file.MP4", 21))
        self.assertEqual(self.request.call_args.args[0], "PROPFIND")
        self.assertEqual(self.request.call_args.args[1].rstrip("/"), BASE.rstrip("/") + DIRECTORY[4:-1])
        self.assertEqual(self.request.call_args.kwargs["headers"]["Depth"], "1")

    def test_no_ambiguous_success(self):
        wrong_folder = listing(("name.mp4", 123))
        wrong_folder.content = wrong_folder.content.replace(b"Ops", b"Other")
        for bad in (Mock(status_code=401), Mock(status_code=500), wrong_folder,
                    Mock(status_code=207, content=b'<multistatus/>'),
                    listing(("a.mp4", 0)), listing(("a.mp4", "unknown")),
                    listing(("a.mp4", 1), ("b.mp4", 2))):
            self.request.return_value = bad
            with self.assertRaises(delivery.DeliveryError):
                delivery.current(self.target, FOLDER)

    def test_verified_move(self):
        self.request.side_effect = [listing(), Mock(status_code=201), listing((NAME, 123))]
        self.assertEqual(delivery.publish(self.target, FOLDER, self.video, NAME), (NAME, 123))
        self.target.ensure_collection.assert_called_once_with(FOLDER)
        staged = self.target.upload.call_args.args[1]
        self.assertFalse(staged[-1].endswith(".mp4"))
        self.target.has_same_size.assert_called_once_with(staged, 123)
        move = self.request.call_args_list[1]
        self.assertEqual(move.args[0], "MOVE")
        self.assertEqual(move.kwargs["headers"]["Overwrite"], "F")
        self.assertTrue(move.kwargs["headers"]["Destination"].endswith(quote(NAME)))

    @patch("deliver_daily_commentary.time.sleep")
    def test_lost_move_response_readback(self, sleep):
        self.request.side_effect = [listing(), requests.Timeout(), listing((NAME, 123))]
        self.assertEqual(delivery.publish(self.target, FOLDER, self.video, NAME), (NAME, 123))
        self.assertEqual(self.request.call_count, 3)
        self.target.upload.assert_called_once()

    def test_invalid_size_blocks_publish(self):
        self.target.has_same_size.return_value = False
        with self.assertRaises(delivery.DeliveryError):
            delivery.publish(self.target, FOLDER, self.video, NAME)
        self.request.assert_not_called()
        self.target.has_same_size.return_value = True
        self.request.side_effect = [listing(), Mock(status_code=201), listing((NAME, 122))]
        with self.assertRaises(delivery.DeliveryError):
            delivery.publish(self.target, FOLDER, self.video, NAME)

    def run_cli(self, command, *args, root="Ops"):
        log = io.StringIO()
        stream = mock_open()
        env = {"JIANGUOYUN_REMOTE_ROOT": root, "GITHUB_OUTPUT": "test-output"}
        with patch.dict(os.environ, env, clear=True), patch("builtins.open", stream), \
             patch.object(delivery, "build_webdav_target", return_value=self.target), \
             redirect_stdout(log), redirect_stderr(log):
            status = delivery.main([command, "--day", DAY, *args])
        output = "".join(c.args[0] for c in stream().write.call_args_list)
        return status, output, log.getvalue()

    def test_cli_counts_and_skips_existing(self):
        self.request.side_effect = [listing(), listing((NAME, 123)), listing((NAME, 123))]
        self.assertEqual(self.run_cli("check"), (0, "delivered=false\n", "files=0 bytes=0\n"))
        self.assertEqual(self.run_cli("check"), (0, "delivered=true\n", "files=1 bytes=123\n"))
        self.request.side_effect = [listing((NAME, 123)), listing((NAME, 124)), listing(("other.mp4", 123))]
        with patch.object(Path, "read_text", return_value='{"title":"主题","institution":"机构"}'), \
                patch.object(Path, "stat", return_value=Mock(st_size=123)):
            args = ["upload", "--video", "video", "--metadata", "metadata"]
            self.assertEqual(self.run_cli(*args), (0, "delivered=true\n", "files=1 bytes=123\n"))
            for _ in range(2):
                self.assertEqual(self.run_cli(*args)[0], 1)
        self.target.upload.assert_not_called()

    def test_no_fallback_or_raw_errors(self):
        self.assertEqual(self.run_cli("check", root="")[0], 1)
        self.request.assert_not_called()
        self.request.side_effect = requests.Timeout(BASE + NAME)
        code, output, log = self.run_cli("check")
        self.assertEqual((code, output), (1, ""))
        self.assertNotIn(BASE, log)
        self.assertNotIn(NAME, log)


if __name__ == "__main__":
    unittest.main()
