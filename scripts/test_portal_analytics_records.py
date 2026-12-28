#!/usr/bin/env python3
"""Storage contracts tested against small in-memory R2 fixtures only."""

import hashlib
import io
import json
import os
import unittest
from datetime import date
from unittest.mock import patch

import portal_analytics_day_cache as cache
import summarize_portal_growth_range as growth
from portal_analytics_records import BATCH_SCHEMA, decode_analytics_records, read_analytics_records

DAY = date(2026, 11, 2)
NEXT = date(2026, 11, 3)
FIRST = {"id": "first", "date": str(DAY), "type": "page_view", "ts": f"{DAY}T23:59:00+08:00",
         "visitor_id": "private-v", "session_id": "private-s", "session_started_at": f"{DAY}T23:59:00+08:00",
         "referrer_host": "google.com", "landing_path": "/reports/", "path": "/reports/"}
SECOND = {**FIRST, "id": "second", "date": str(NEXT), "ts": f"{NEXT}T00:01:00+08:00",
          "type": "report_open", "path": "/report.html"}
THIRD = {**SECOND, "id": "third", "type": "download_success"}


def encode(value):
    return json.dumps(value).encode()


def batch(*rows):
    return encode({"schema": BATCH_SCHEMA, "events": rows})


class Store:
    def __init__(self):
        self.data = {}
        self.gets, self.puts = [], []
        self.reject = False

    def list_objects_v2(self, *, Bucket, Prefix, **kwargs):
        return {"Contents": [{"Key": key, "Size": len(raw), "ETag": hashlib.sha256(raw).hexdigest()}
                             for key, raw in sorted(self.data.items()) if key.startswith(Prefix)]}

    def get_object(self, *, Bucket, Key):
        self.gets.append(Key)
        return {"Body": io.BytesIO(self.data[Key])}

    def put_object(self, *, Bucket, Key, Body, ContentType, CacheControl):
        self.puts.append((Bucket, Key, CacheControl))
        if self.reject:
            raise RuntimeError("private storage failure")
        self.data[Key] = Body


@patch.dict(os.environ, {"PORTAL_ANALYTICS_DAY_CACHE": "1", "R2_BUCKET": "private"})
class AnalyticsRecordsTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.key = f"{cache.SOURCES[0]}/{DAY}/legacy.json"
        self.other = f"{cache.SOURCES[0]}/{NEXT}/bundle.json"
        self.store.data[self.key] = encode(FIRST)
        self.store.data[self.other] = batch(SECOND, THIRD)

    def test_malformed_member_retries_whole_mirror_and_never_returns_partial(self):
        self.assertEqual(decode_analytics_records(b'{"type":"page_view"}'), [{"type": "page_view"}])
        for bad in (batch(), batch(SECOND, {}), batch(SECOND, {"type": "page_view"}),
                    batch({"events": [FIRST], "id": "nested", "type": "page_view"}),
                    b'{"schema":"future","events":[]}'):
            self.store.data["bad"] = bad
            self.assertEqual(read_analytics_records(self.store, "private", ["bad", self.other]), [SECOND, THIRD])
            self.assertIsNone(read_analytics_records(self.store, "private", ["bad"]))

    def test_reuse_preserves_session_attribution_across_midnight_without_rewriting(self):
        with patch.object(growth, "r2_client", return_value=self.store):
            original, coverage = growth.load_r2_range_events(DAY, NEXT)
            self.assertEqual(original, [FIRST, SECOND, THIRD])
            self.assertEqual(coverage, [str(DAY), str(NEXT)])
            self.assertTrue(self.store.puts)
            self.assertTrue(all(bucket == "private" and key.startswith(cache.CACHE_ROOT + "/")
                                and cc == "private, no-store" for bucket, key, cc in self.store.puts))
            self.store.gets.clear()
            self.store.puts.clear()
            logs = []
            cached, _ = growth.load_r2_range_events(DAY, NEXT, progress=logs.append)
        self.assertEqual(original, cached)
        self.assertNotIn("private", str(logs))
        self.assertFalse(self.store.puts)
        self.assertTrue(all(key.startswith(cache.CACHE_ROOT) for key in self.store.gets))
        review = growth.build_growth_review(cached, str(DAY), str(NEXT))
        self.assertEqual(review["totals"]["sessions"], 1)
        self.assertEqual(review["totals"]["organic_search_sessions"], 1)
        self.assertEqual(review["totals"]["download_success_sessions"], 1)

    def test_late_backup_only_and_same_size_replacement_invalidate_cache(self):
        self.assertEqual(cache.load_day(self.store, "private", DAY), [FIRST])
        self.store.data[f"{cache.SOURCES[1]}/{DAY}/late.json"] = batch({**FIRST, "id": "late"})
        self.assertEqual(len(cache.load_day(self.store, "private", DAY)), 2)
        self.store.data[self.key] = encode({**FIRST, "id": "newer"})
        fresh = cache.load_day(self.store, "private", DAY)
        self.assertEqual([row["id"] for row in fresh], ["newer", "late"])
        del self.store.data[self.key]
        self.assertEqual(cache.load_day(self.store, "private", DAY), fresh[1:])

    def test_corrupt_part_reloads_sources_and_preserves_chunk_order(self):
        with patch.object(cache, "CHUNK_BYTES", 420):
            self.assertEqual(cache.load_day(self.store, "private", NEXT), [SECOND, THIRD])
            parts = [key for key in self.store.data if key.endswith(".gz")]
            self.assertEqual(len(parts), 2)
            self.assertEqual(cache.load_day(self.store, "private", NEXT), [SECOND, THIRD])
            self.store.data[parts[-1]] = b"broken"
            self.store.gets.clear()
            self.assertEqual(cache.load_day(self.store, "private", NEXT), [SECOND, THIRD])
            self.assertIn(self.other, self.store.gets)

    def test_change_during_read_retries_and_only_persists_final_snapshot(self):
        def update(row):
            if row["phase"] == "reading":
                self.store.data[self.key] = encode({**FIRST, "id": "updated"})
        rows = cache.load_day(self.store, "private", DAY, progress=update)
        self.assertEqual(rows[0]["id"], "updated")
        self.assertEqual(len(self.store.puts), 2)
        self.assertEqual(cache.load_day(self.store, "private", DAY), rows)

    def test_read_failure_never_commits_partial_and_cache_failure_keeps_valid_report(self):
        self.store.data[self.key] = b"{}"
        with self.assertRaisesRegex(RuntimeError, "object read failed"):
            cache.load_day(self.store, "private", DAY)
        self.assertFalse(self.store.puts)
        self.store.reject = True
        logs = []
        self.assertEqual(cache.load_day(self.store, "private", NEXT, progress=logs.append), [SECOND, THIRD])
        self.assertNotIn("private", str(logs))
        self.assertTrue(any(row["phase"] == "cache_write_skipped" for row in logs))

    def test_open_day_and_disabled_cache_never_write(self):
        self.store.data[f"{cache.SOURCES[0]}/{date.max}/new.json"] = batch(FIRST)
        self.assertEqual(cache.load_day(self.store, "private", date.max), [FIRST])
        with patch.dict(os.environ, {"PORTAL_ANALYTICS_DAY_CACHE": ""}):
            self.assertEqual(cache.load_day(self.store, "private", DAY), [FIRST])
        self.assertFalse(self.store.puts)
        self.assertFalse(any(key.startswith(cache.CACHE_ROOT) for key in self.store.gets))


class OrderedPartitionTests(unittest.TestCase):
    def test_reverse_completion_retains_original_order_and_cross_day_sessions(self):
        from threading import Event
        ready = Event()
        history = []

        def delayed(client, bucket, day, progress):
            if day == DAY:
                self.assertTrue(ready.wait(3))
                return [FIRST]
            ready.set()
            return [SECOND, THIRD]

        with patch.dict(os.environ, {"R2_BUCKET": "private", "PORTAL_ANALYTICS_DAY_WORKERS": "2"}), \
             patch.object(growth, "r2_client"), patch.object(growth, "load_day", side_effect=delayed):
            rows, days = growth.load_r2_range_events(DAY, NEXT, progress=history.append)
        self.assertEqual(rows, [FIRST, SECOND, THIRD])
        self.assertEqual(days, [str(DAY), str(NEXT)])
        self.assertEqual([row["total_read"] for row in history], [1, 3])
        review = growth.build_growth_review(rows, str(DAY), str(NEXT))
        self.assertEqual(review["totals"]["download_success_sessions"], 1)

    def test_partial_partition_never_returns_a_shortened_range(self):
        def load(client, bucket, day, progress):
            if day == NEXT:
                raise RuntimeError("unreadable")
            return [FIRST]
        with patch.dict(os.environ, {"R2_BUCKET": "private", "PORTAL_ANALYTICS_DAY_WORKERS": "3"}), \
             patch.object(growth, "r2_client"), patch.object(growth, "load_day", side_effect=load):
            with self.assertRaisesRegex(RuntimeError, "unreadable"):
                growth.load_r2_range_events(DAY, NEXT)

    def test_limit(self):
        for value in ["-1", "0", "4", "bad"]:
            with patch.dict(os.environ, {"PORTAL_ANALYTICS_DAY_WORKERS": value}):
                with self.assertRaises(ValueError):
                    growth.read_parallelism()


if __name__ == "__main__":
    unittest.main()
