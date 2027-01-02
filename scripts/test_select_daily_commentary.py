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


def search_fixture(valid_index=None, days=14, elapsed_per_download=1, pages=20, samples=None):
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
        return (samples or {}).get(index, good if index == valid_index else bad)

    with (
        patch.dict("os.environ", COMMENTARY_TIEBREAKER="", COMMENTARY_PUBLIC_ORIGIN=""),
        patch.object(selector, "dropbox_access_token", return_value="fixture"),
        patch.object(selector, "list_folder", side_effect=lambda _, path, **kw: listings[path]) as listing,
        patch.object(selector, "download", side_effect=fetch),
        patch.object(selector.time, "monotonic", side_effect=lambda: len(attempts) * elapsed_per_download),
    ):
        selected = selector.select(today, set(), stats)
    return selected, stats, attempts, listing.call_count


class SelectionTests(unittest.TestCase):
    @patch.dict("os.environ", COMMENTARY_PUBLIC_ORIGIN="https://example.invalid/")
    @patch.object(selector.requests, "get")
    def test_public_hints_are_optional_and_only_exact_public_rows_can_help(self, get):
        row = dict(id="a" * 24, available=True, page_count=20, size_bytes=1_200_000)
        response = get.return_value.__enter__.return_value
        response.status_code = 200

        def data(rows, count=None):
            response.iter_content.return_value = [json.dumps(
                dict(item_count=len(rows) if count is None else count, items=rows)).encode()]
            return selector.catalog_page_hints()

        bad = [dict(row, available=False), dict(row, page_count=True), dict(row, size_bytes=-1), {}, None]
        self.assertEqual(data([row, *bad]), {("a" * 24, 1_200_000): 20})
        self.assertEqual(get.call_args.args, ("https://example.invalid/data/catalog.json",))
        self.assertFalse(get.call_args.kwargs["allow_redirects"])
        self.assertNotIn("headers", get.call_args.kwargs)
        self.assertEqual(data([row], 2), {})
        self.assertEqual(data([row, row]), {})
        response.status_code = 302
        self.assertEqual(data([row]), {})
        get.side_effect = selector.requests.Timeout("private")
        self.assertEqual(selector.catalog_page_hints(), {})

    @staticmethod
    def indexed(n, pages=20, size=1_200_000):
        return {(selector.report_id_for_content_hash(f"{i:04x}" * 16), size): pages for i in n}

    @patch.object(selector, "catalog_page_hints")
    def test_late_plausible_candidates_take_priority_but_must_pass_actual_inspection(self, hints):
        hints.return_value = {**self.indexed([18, 19]), **self.indexed([0], size=123)}
        selected, stats, attempts, _ = search_fixture(valid_index=19)
        self.assertEqual(attempts, [18, 19])
        self.assertEqual((stats["matched"], stats["length"], selected[0]["pages"]), (2, 1, 20))
        hints.return_value = self.indexed(range(20), pages=2)
        selected, stats, attempts, _ = search_fixture(days=1, valid_index=0)
        self.assertEqual(attempts, [0])
        self.assertEqual((selected[0]["pages"], stats["matched"]), (20, 0))

    @patch.object(selector, "catalog_page_hints")
    def test_empty_original_sample_expands_only_for_distinct_matches_within_budget(self, hints):
        hints.return_value = self.indexed(range(280))
        selected, stats, attempts, _ = search_fixture(valid_index=39)
        self.assertGreater(len(attempts), selector.MAX_TRIES)
        self.assertEqual(stats["matched"], len(attempts))
        self.assertEqual((selected[0]["pages"], attempts[-1]), (20, 39))
        selected, stats, attempts, _ = search_fixture()
        self.assertIsNone(selected)
        self.assertEqual(len(attempts), len(set(attempts)))
        self.assertEqual(len(attempts), selector.MAX_MATCHED_TRIES)
        with patch.object(selector, "MAX_SEARCH_BYTES", 2_400_000):
            selected, stats, attempts, _ = search_fixture(valid_index=2)
        self.assertIsNone(selected)
        self.assertEqual((attempts, stats["size_limit"]), ([0, 1], 1))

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

    def test_rejected_page_cannot_claim_text_from_an_accepted_page(self):
        with fitz.open(stream=document(), filetype="pdf") as pdf:
            page = pdf[0]
            blocks = [b[4] for b in page.get_text("blocks")]
            intro = blocks[-1].split(". ")[0] + "."
            seen = set()
            self.assertEqual(selector.prose(page, [intro] * 5, seen), [])
            self.assertFalse(seen)
            with patch.object(fitz.Page, "search_for", return_value=[]):
                self.assertEqual(selector.prose(page, blocks, seen), [])
            self.assertFalse(seen)
            self.assertEqual(len(selector.prose(page, blocks, seen)), 10)
            self.assertEqual(selector.prose(page, blocks, seen), [])

    def test_later_anchor_can_qualify_a_readable_page(self):
        with fitz.open(stream=document(), filetype="pdf") as pdf:
            page = pdf[0]
            blocks = [b[4] for b in page.get_text("blocks")]
            with patch.object(fitz.Page, "search_for", side_effect=[[]] * 5 + [[1]]):
                self.assertEqual(len(selector.prose(page, blocks, set())), 10)

    def test_reserve_requires_enough_unique_searchable_prose_and_preserves_exclusions(self):
        for count, repetitions in [(4, 14), (7, 10), (8, 8)]:
            raw = document(body=count, repetitions=repetitions)
            self.assertIsNone(selector.inspect_pdf(raw))
            info = selector.inspect_pdf(raw, allow_reserve=True)
            self.assertTrue(info["reserve"])
            self.assertEqual(info["verified_pages"], count)
            self.assertEqual(info["excluded_pages"], list(range(count + 1, 13)))
        for config in (dict(body=3, repetitions=19), dict(body=4, repetitions=13)):
            with self.subTest(**config):
                self.assertIsNone(selector.inspect_pdf(document(**config), allow_reserve=True))

    def test_short_anchors_and_a_single_sentence_per_page_cannot_certify_a_reserve(self):
        raw = document(body=7)
        stats = Counter()

        def find(page, phrase, **_):
            if len(phrase.split()) == 7 or "product 0 " in phrase:
                return [1]
            return []

        with patch.object(fitz.Page, "search_for", find):
            self.assertIsNone(selector.inspect_pdf(raw, stats, allow_reserve=True))
        self.assertEqual(stats, {"insufficient_matches": 1})

    def test_reserve_waits_for_preferred_documents_even_in_later_passes(self):
        samples = {0: document(body=7)}
        selected, stats, attempts, _ = search_fixture(valid_index=6, pages=31, samples=samples)
        self.assertEqual(stats["reserves"], 1)
        self.assertIn(6, attempts)
        self.assertEqual(selected[0]["pages"], 31)
        self.assertFalse(selected[0].get("reserve"))

    def test_best_reserve_survives_exhaustion_and_all_budgets_without_redownload(self):
        first, better = document(body=4, repetitions=14), document(body=7)
        selected, stats, attempts, _ = search_fixture(samples={0: first, 20: better, 6: first})
        self.assertEqual((len(attempts), len(set(attempts))), (selector.MAX_TRIES,) * 2)
        self.assertEqual((stats["reserves"], stats["attempt_limit"]), (3, 1))
        self.assertEqual(selected[1], better)
        self.assertTrue(selected[0]["reserve"])
        selected, stats, attempts, _ = search_fixture(
            samples={0: first}, elapsed_per_download=selector.SEARCH_SECONDS)
        self.assertEqual((attempts, stats["time_limit"]), ([0], 1))
        self.assertEqual(selected[1], first)
        with patch.object(selector, "MAX_SEARCH_BYTES", 1_200_000):
            selected, stats, attempts, _ = search_fixture(samples={0: first})
        self.assertEqual((attempts, stats["size_limit"]), ([0], 1))
        self.assertEqual(selected[1], first)

    @patch.object(selector, "dropbox_access_token", return_value="fixture")
    @patch.object(selector, "list_folder")
    @patch.object(selector, "download")
    @patch.dict("os.environ", COMMENTARY_TIEBREAKER="", COMMENTARY_PUBLIC_ORIGIN="")
    def test_staged_inputs_are_bounded_ranked_unique_and_never_logged(self, download, listing, token):
        rows = {k: document(body=n, repetitions=r) for k, n, r in [
            ("a", 4, 14), ("b", 5, 12), ("c", 6, 10),
            ("d", 7, 9), ("e", 7, 10), ("f", 8, 9),
        ]}
        folder = {".tag": "folder", "name": "261213", "path_lower": "/private/261213"}
        listing.side_effect = [[folder], [entry(k) for k in "abcdefaf"]]
        download.side_effect = lambda _, row: rows[row["content_hash"][0]]
        with TemporaryDirectory() as td:
            output = Path(td) / "private"
            logs = io.StringIO()
            with redirect_stdout(logs), redirect_stderr(logs):
                code = selector.main(["--day", "2026-12-13", "--output-dir", str(output)])
            self.assertEqual(code, 0, logs.getvalue())
            self.assertEqual(download.call_count, 6)
            self.assertEqual(len(list(output.rglob("*.pdf"))), 5)
            self.assertIn("alternates=4", logs.getvalue())
            self.assertNotIn("private", logs.getvalue())
            for i, letter in enumerate("fedcb"):
                slot = output if not i else output / "alternates" / str(i)
                info = json.loads((slot / "selected.json").read_text())
                self.assertEqual(info.get("alternate_count", 0), 0 if i else 4)
                self.assertEqual(info["content_hash"], letter * 64)
                self.assertNotIn(info["content_hash"], logs.getvalue())
                self.assertEqual((slot / "report.pdf").read_bytes(), rows[letter])

    def test_preferred_input_does_not_discard_earlier_verified_options(self):
        alternates = []
        available = [(0, k * 64, entry(k), "fixture", False) for k in "ab"]
        with patch.object(selector, "dropbox_access_token", return_value="fixture"), \
                patch.object(selector, "catalog_page_hints", return_value={}), \
                patch.object(selector, "candidate_batches", return_value=[
                    (date(2026, 12, 13), available, False)]), \
                patch.object(selector, "download", side_effect=[document(body=7), document()]):
            primary = selector.select(date(2026, 12, 13), set(), Counter(), alternates=alternates)
        self.assertEqual(primary[0]["content_hash"], "b" * 64)
        self.assertEqual([row[0]["content_hash"] for row in alternates], ["a" * 64])

    def test_page_length_text_quality_and_publisher(self):
        for config in (dict(count=11), dict(count=37), dict(repeated=True),
                       dict(repetitions=5), dict(encrypted=True), dict(label="Jefferies")):
            with self.subTest(**config):
                raw = document(**config)
                self.assertIsNone(selector.inspect_pdf(raw))
                self.assertIsNone(selector.inspect_pdf(raw, allow_reserve=True))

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
