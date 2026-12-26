"""Offline checks using generated searchable text, never real report data."""
import hashlib
import io
import json
from collections import Counter
from contextlib import redirect_stdout, redirect_stderr
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import pymupdf as fitz

import select_daily_commentary as selector


def document(count=12, body=8, repetitions=10, encrypted=False, repeated=False, label=""):
    with fitz.open() as pdf:
        for num in range(count):
            page = pdf.new_page()
            index = 1 if repeated else num
            text = " ".join(
                f"In market {index} we expect demand for product {item} to rise as stronger consumer "
                "spending increases the number of orders for local suppliers."
                for item in range(repetitions))
            if num >= body:
                text = ("Important disclosures\n" + text if num % 2 else
                        "Revenue  Profit  Market  Volume   1.23  156  78.2  23.5\n" * 40)
            if page.insert_textbox((40, 40, 530, 790), label + "\n" + text, fontsize=10) < 0:
                raise AssertionError("Fixture does not fit")
        if encrypted:
            return pdf.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw="fixture", user_pw="test")
        return pdf.tobytes()


def entry(letter, name="UBS private outlook.pdf"):
    return {".tag": "file", "content_hash": letter * 64, "size": 1_200_000, "name": name,
            "path_display": "/private/" + name}


def search_fixture(valid_index=None, days=14, elapsed_per_download=1, pages=20):
    """Provide 20 private candidates per day, plus duplicate paths and folder aliases."""
    today = date(2026, 12, 26)
    folders = []
    listings = {}
    for age in range(days):
        day = today - timedelta(days=age)
        rows = [dict(entry("a"), content_hash=f"{age * 20 + i:04x}" * 16) for i in range(20)]
        for fmt in (("%Y%m%d", "%y%m%d") if not age else ("%y%m%d",)):
            name = day.strftime(fmt)
            path = "/private/" + name
            folders.append({".tag": "folder", "name": name, "path_lower": path})
            listings[path] = [*rows, rows[0]]
    listings[selector.DEFAULT_DROPBOX_ROOT] = folders
    bad, good = document(count=1), document(count=pages)
    attempts = []
    stats = Counter()

    def fetch(_token, row):
        index = int(row["content_hash"][:4], 16)
        attempts.append(index)
        return good if index == valid_index else bad

    with (
        patch.dict("os.environ", COMMENTARY_TIEBREAKER=""),
        patch.object(selector, "dropbox_access_token", return_value="fixture"),
        patch.object(selector, "list_folder", side_effect=lambda _, path, **kw: listings[path]) as listing,
        patch.object(selector, "download", side_effect=fetch),
        patch.object(selector.time, "monotonic", side_effect=lambda: len(attempts) * elapsed_per_download),
    ):
        selected = selector.select(today, set(), stats)
    return selected, stats, attempts, listing.call_count


class SelectionTests(unittest.TestCase):
    def test_cross_day_search_includes_fourteenth_day_within_original_budget(self):
        selected, stats, attempts, _ = search_fixture(valid_index=13 * 20)
        self.assertEqual(selected[0]["source_date"], "2026-12-13")
        self.assertEqual(attempts[:13], [*range(6), *range(20, 26), 40])
        self.assertLessEqual(len(attempts), 48)
        self.assertEqual((stats["days"], stats["revisited"]), (14, 0))

    def test_second_pass_starts_with_newest_untried_file_after_48_rejections(self):
        selected, stats, attempts, listings = search_fixture(valid_index=6)
        self.assertEqual(selected[0]["source_date"], "2026-12-26")
        self.assertEqual((len(attempts), attempts[-1], listings), (49, 6, 16))
        self.assertEqual((stats["length"], stats["revisited"]), (48, 1))

    def test_exhaustion_caps_downloads_and_deduplicates_across_passes(self):
        for days, expected in [(14, 72), (4, 66)]:
            with self.subTest(days=days):
                selected, stats, attempts, _ = search_fixture(days=days)
                self.assertIsNone(selected)
                self.assertEqual(len(attempts), len(set(attempts)))
                self.assertEqual(len(attempts), expected)
                self.assertEqual(stats["attempt_limit"], int(expected == selector.MAX_TRIES))
                self.assertEqual(stats["length"], expected)
                self.assertNotIn("private", selector.diagnostics(stats))

    def test_stop_starting_downloads_on_timeout_and_retain_valid_fallback(self):
        selected, stats, attempts, _ = search_fixture(
            valid_index=0, pages=31, elapsed_per_download=selector.SEARCH_SECONDS)
        self.assertEqual(attempts, [0])
        self.assertEqual(stats["time_limit"], 1)
        self.assertEqual(selected[0]["pages"], 31)

    def test_native_body_anchors_and_one_based_exclusions(self):
        info = selector.inspect_pdf(document())
        self.assertEqual((info["pages"], info["body_pages"]), (12, 8))
        self.assertEqual(info["excluded_pages"], [9, 10, 11, 12])
        self.assertGreaterEqual(info["body_chars"], 8000)

    def test_page_length_text_quality_and_publisher(self):
        for config in (dict(count=11), dict(count=37), dict(body=7), dict(repeated=True),
                       dict(repetitions=5), dict(encrypted=True), dict(label="Jefferies")):
            with self.subTest(**config):
                self.assertIsNone(selector.inspect_pdf(document(**config)))

    def test_history_retired_and_unknown_issuers_are_ignored(self):
        entries = [entry("a"), entry("b"), entry("c", "JEF outlook.pdf"),
                   entry("d", "unknown.pdf"), entry("e")]
        old = {selector.report_id_for_content_hash("b" * 64)}
        rows = list(selector.candidates(entries, {"a" * 64}, old))
        self.assertEqual([(r[1], r[3]) for r in rows], [("e" * 64, "瑞银")])

    @patch.object(selector, "dropbox_post_with_retry")
    def test_hash_across_block_boundary_and_changed_source(self, post):
        raw = b"x" * (4 * 1024 * 1024) + b"y"
        row = entry("a")
        row["size"] = len(raw)
        post.return_value.__enter__.return_value.content = raw
        with self.assertRaises(ValueError):
            selector.download("fixture", row)
        row["content_hash"] = hashlib.sha256(
            hashlib.sha256(raw[:-1]).digest() + hashlib.sha256(raw[-1:]).digest()).hexdigest()
        self.assertEqual(selector.download("fixture", row), raw)

    @patch.object(selector, "dropbox_access_token", return_value="fixture")
    @patch.object(selector, "list_folder")
    @patch.object(selector, "download")
    def test_cli_window_fallback_preferred_length_and_private_logs(self, download, listing, token):
        folders = [{".tag": "folder", "name": s, "path_lower": "/private/" + s}
                   for s in ["261213", "20261212", "261129", "261128"]]
        listing.side_effect = [folders, [entry("a")], [entry("c"), entry("b"), entry("d")]]
        def fetch(_token, row):
            print("private")
            if row["content_hash"].startswith("b"):
                raise ValueError("private")
            return document(count=31 if row["content_hash"].startswith("c") else 20)
        download.side_effect = fetch
        with TemporaryDirectory() as td:
            output = Path(td) / "private"
            history = Path(td) / "history.json"
            history.write_text(json.dumps({"2026-12-11": "a" * 64}))
            logs = io.StringIO()
            with redirect_stdout(logs), redirect_stderr(logs):
                result = selector.main(["--day", "2026-12-12", "--output-dir", str(output),
                                        "--history", str(history)])
            self.assertEqual(result, 0, logs.getvalue())
            self.assertNotIn("private", logs.getvalue())
            self.assertTrue((output / "report.pdf").read_bytes().startswith(b"%PDF"))
            info = json.loads((output / "selected.json").read_bytes())
            self.assertEqual(info["source_date"], "2026-11-29")
            self.assertEqual(info["content_hash"], "d" * 64)
            self.assertEqual(info["pages"], 20)
            self.assertEqual(info["title"], "UBS private outlook")
            self.assertEqual(info["institution"], "瑞银")
            self.assertEqual(download.call_count, 3)
            self.assertEqual(listing.call_count, 3)

    @patch.object(selector, "dropbox_access_token", side_effect=RuntimeError("private"))
    def test_invalid_history_and_errors_do_not_disclose_inputs(self, token):
        with TemporaryDirectory() as td:
            path = Path(td) / "private"
            args = ["--day", "2026-12-12", "--output-dir", td, "--history", str(path)]
            log = io.StringIO()
            with redirect_stdout(log), redirect_stderr(log):
                self.assertEqual(selector.main(args), 1)
                path.write_text('{"2026-12-11":"private"}')
                self.assertEqual(selector.main(args), 1)
            self.assertEqual(token.call_count, 1)
            self.assertNotIn("private", log.getvalue())
            self.assertFalse((Path(td) / "report.pdf").exists())


if __name__ == "__main__":
    unittest.main()
