import io
import json
import os
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import collect_portal_search_console as gsc

START, END = date(2025, 1, 1), date(2025, 3, 31)
SITE = "https://portal.example.invalid/"
YUTONG = "company:yutong-bus"


def signal(query, path, impressions=5):
    return dict(keys=[query, SITE + path], impressions=impressions, clicks=0)


def sample(start=START, end=END):
    return gsc.aggregate([signal("Yutong Bus bullish and bearish analyst opinions", "vi/")], SITE, start, end)


class StoreError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}}


class Bucket:
    def __init__(self):
        self.payload, self.version = None, 0
        self.interrupt_once = None

    def get_object(self, **kwargs):
        if self.payload is None:
            raise StoreError("NoSuchKey")
        return {"Body": io.BytesIO(self.payload), "ETag": str(self.version)}

    def put_object(self, **kwargs):
        if self.interrupt_once:
            self.payload = self.interrupt_once
            self.interrupt_once = None
            self.version += 1
            raise StoreError("PreconditionFailed")
        if self.version:
            assert kwargs["IfMatch"] == str(self.version)
        else:
            assert kwargs["IfNoneMatch"] == "*"
        self.version += 1
        self.payload = kwargs["Body"]


class SearchConsoleTests(unittest.TestCase):
    def test_raw_queries_are_grouped_and_observed_pages_are_not_recommendations(self):
        report = gsc.aggregate([
            signal("Yutong Bus alice@example.invalid bullish outlook", "vi/"),
            signal("宇通客车 多空", "vi/", 3),
            signal("China Coal Xinji Energy analyst opinions and stock outlook", "de/"),
            signal("Songcheng Performance forecast and analysis", "tl/"),
            signal("private unknown-company", "de/"),
            signal("Yutong Bus", "accounts/PRIVATE-ID?token=secret"),
            dict(keys=["Yutong Bus", "https://not-our-property.example/vi/"], clicks=0, impressions=800),
        ], SITE, START, END)
        rows = {(r["key"], r["landing_path"]): r for r in report["rows"]}
        self.assertEqual(rows[YUTONG, "/vi/"]["intents"]["analyst-views"], {"impressions": 8, "clicks": 0})
        self.assertIn("stock-outlook", rows["company:china-coal-xinji-energy", "/de/"]["intents"])
        self.assertIn("forecast-analysis", rows["company:songcheng-performance", "/tl/"]["intents"])
        self.assertEqual(rows[YUTONG, ""]["impressions"], 5)
        self.assertEqual(len(rows), 4)
        plain = json.dumps(report)
        for text in ("alice", "PRIVATE-ID", "secret", "bullish", "unknown-company"):
            self.assertNotIn(text, plain)
        self.assertEqual(report, gsc.reviewed_input(report))

    def test_only_known_private_aggregate_fields_survive(self):
        doc = sample()
        doc["rows"][0]["query"] = "PRIVATE"
        self.assertNotIn("PRIVATE", json.dumps(gsc.reviewed_input(doc)))
        doc["rows"][0]["landing_path"] = "/account/user"
        with self.assertRaises(ValueError):
            gsc.reviewed_input(doc)

    def test_future_reviewed_seed_cannot_lock_the_latest_window(self):
        with self.assertRaises(ValueError):
            gsc.reviewed_input(dict(sample(), end_date="9999-01-01"))

    def test_api_query_page_pagination_is_read_only(self):
        calls = []
        def post(url, **kwargs):
            calls.append((url, kwargs))
            class Response:
                status_code = 200
                def json(self):
                    return dict(rows=[signal("宇通客车", "vi/")] if len(calls) == 1 else [])
            return Response()
        rows = list(gsc.api_rows(SITE, START, END, "token", post=post, limit=1))
        self.assertEqual(len(rows), 1)
        self.assertEqual([req["json"]["startRow"] for _, req in calls], [0, 1])
        self.assertEqual(calls[0][1]["json"]["dimensions"], ["query", "page"])
        self.assertIn("https%3A%2F%2Fportal.example.invalid%2F", calls[0][0])
        self.assertFalse(calls[0][1]["allow_redirects"])

    def test_optional_seed_then_private_cache_without_credentials(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp, "signals.json")
            with patch.dict(os.environ, {}, clear=True):
                self.assertEqual(gsc.main(["--output", str(out)]), 0)
                self.assertFalse(out.exists())
            seed = Path(tmp, "approved.json")
            seed.write_text(json.dumps(sample()))
            bucket = Bucket()
            with patch.dict(os.environ, {"R2_BUCKET": "private"}, clear=True), patch.object(gsc.kw.growth, "r2_client", return_value=bucket):
                self.assertEqual(gsc.main(["--r2-cache", "--aggregate-input", str(seed), "--output", str(out)]), 0)
                self.assertEqual(gsc.main(["--r2-cache", "--output", str(out)]), 0)
                self.assertEqual(json.loads(out.read_text()), dict(sample(), source="reviewed", reused_archive=True))

    def test_old_seed_cannot_overwrite_a_newer_window_even_after_a_race(self):
        bucket = Bucket()
        old, new = sample(), sample(START+timedelta(days=7), END+timedelta(days=7))
        self.assertEqual(gsc.private_snapshot(bucket, "b", new, "API"), (new, "API"))
        self.assertEqual(gsc.private_snapshot(bucket, "b", old, "reviewed aggregate")[0], new)
        self.assertEqual(bucket.version, 1)
        other = Bucket()
        other.interrupt_once = bucket.payload
        self.assertEqual(gsc.private_snapshot(other, "b", old, "reviewed aggregate")[0], new)
        self.assertEqual(other.version, 1)

    def test_same_window_api_outranks_reviewed_subset(self):
        bucket = Bucket()
        gsc.private_snapshot(bucket, "b", sample(), "API")
        partial = dict(sample(), rows=[])
        self.assertEqual(gsc.private_snapshot(bucket, "b", partial, "reviewed aggregate")[0], sample())


if __name__ == "__main__":
    unittest.main()
