from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import json
from threading import Lock
import unittest
from unittest.mock import patch

import wechat_flash_ledger as ledger


class ConditionalError(Exception):
    def __init__(self, code, status):
        self.response = {"Error":{"Code":code}, "ResponseMetadata":{"HTTPStatusCode":status}}


class Store:
    def __init__(self):
        self.lock = Lock()
        self.data = None
        self.version = 0

    def get_object(self, **kw):
        with self.lock:
            if self.data is None:
                raise ConditionalError("NoSuchKey", 404)
            return {"Body":BytesIO(self.data), "ETag":str(self.version)}

    def put_object(self, *, Body, IfMatch=None, IfNoneMatch=None, **kw):
        with self.lock:
            if (IfNoneMatch == "*" and self.data is not None) or (IfMatch and IfMatch != str(self.version)):
                raise ConditionalError("PreconditionFailed", 412)
            self.data = Body
            self.version += 1


class DailyLedger(unittest.TestCase):
    def test_all_workers_share_daily_headroom_including_ambiguous_charges(self):
        store = Store()
        store.data = b'{"past":{"settled":true,"micros":9800000}}'
        with patch.object(ledger, "build_r2_client", return_value=store), patch.object(ledger, "r2_bucket", return_value="private"):
            def claim(i):
                try:
                    return ledger.reserve(str(i), .10)
                except RuntimeError as exc:
                    self.assertIn("budget", str(exc))
                    return None
            with ThreadPoolExecutor(8) as pool:
                claimed = [r for r in pool.map(claim, range(8)) if r is not None]
            self.assertEqual(len(claimed), 2)
            ledger.settle(claimed[0], "0.0219")
            ledger.settle(claimed[0], "0.0219")
            with self.assertRaises(ValueError):
                ledger.settle(claimed[0], .03)
            ledger.reserve("next", .06)
            with self.assertRaises(RuntimeError):
                ledger.reserve("over", .06)
            self.assertEqual(sum(row["micros"] for row in json.loads(store.data).values()), 9981900)

    def test_first_reservation_and_per_article_limit(self):
        store = Store()
        with patch.object(ledger, "build_r2_client", return_value=store), patch.object(ledger, "r2_bucket", return_value="test"):
            ledger.reserve("1", .1)
            with self.assertRaises(ValueError):
                ledger.reserve("2", .11)
        self.assertEqual(len(json.loads(store.data)), 1)


if __name__ == "__main__":
    unittest.main()
