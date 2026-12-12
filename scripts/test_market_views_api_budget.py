"""Exercise Market Views' real reservation and HTTP boundaries without credentials."""
import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
import unittest
from unittest.mock import Mock, patch

import requests

import market_views_api_budget as budget
from market_views_api_budget import _beijing_day
from deepseek_http import DeepSeekResponseError


DAY = "2026-12-13"
PAYLOAD = {"messages": [{"role": "user", "content": "private 资料"}], "max_tokens": 1000}


class StoreError(Exception):
    def __init__(self, code):
        self.response = {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": 412}}


class Store:
    def __init__(self):
        self.lock = Lock()
        self.objects = {}
        self.writes = 0
        self.lose_ack_on = None

    def get_object(self, *, Bucket, Key):
        with self.lock:
            if Key not in self.objects:
                raise StoreError("NoSuchKey")
            body, version = self.objects[Key]
            return {"ETag": version, "Body": BytesIO(body)}

    def put_object(self, *, Key, Body, IfMatch=None, IfNoneMatch=None, **kwargs):
        with self.lock:
            old = self.objects.get(Key)
            if (old and IfMatch != old[1]) or (not old and IfNoneMatch != "*"):
                raise StoreError("PreconditionFailed")
            self.writes += 1
            self.objects[Key] = (Body, str(self.writes))
            if self.writes == self.lose_ack_on:
                raise TimeoutError("lost acknowledgement")

    def delete_object(self, *, Bucket, Key):
        with self.lock:
            del self.objects[Key]

    def ledger(self, day=DAY):
        key, = [key for key in self.objects if key.endswith("/" + day + ".json")]
        return json.loads(self.objects[key][0])


class DailyBudgetTests(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "DEEPSEEK_API_KEY": "fixture-secret", "R2_BUCKET": "fixture-bucket",
            "DEEPSEEK_USAGE_DIR": str(self.tmp / "usage"), "GITHUB_STEP_SUMMARY": str(self.tmp / "summary"),
        }))
        self.clock = self.enterContext(patch.object(budget, "_beijing_day", return_value=DAY))
        self.enterContext(patch.object(budget, "_account_paused", Event()))
        self.client = self.enterContext(patch.object(budget, "build_r2_client", return_value=self.store))
        self.post = self.enterContext(patch.object(budget.requests, "post"))
        self.response = Mock(status_code=200)
        self.post.return_value = self.response
        self.body = {"choices": [{"message": {"content": "private output"}}],
                     "usage": {"prompt_tokens": 100, "completion_tokens": 5, "prompt_cache_hit_tokens": 95}}
        self.response.json.return_value = self.body
        self.quote = (len("private 资料".encode()) + 256 + 16) * 2 + 1000 * 8

    def send(self, payload=PAYLOAD):
        return budget.budgeted_completion(payload=payload, timeout=10, label="private title",
                                          usage_operation="market_views.ocr")

    def test_isolated_acceptance_probe_leaves_production_ledger_unchanged(self):
        budget._update(self.store, "fixture-bucket", DAY, "live", 250)
        original = dict(self.store.objects)
        budget.check_ledger_storage()
        self.assertEqual(original, self.store.objects)
        self.post.assert_not_called()

    def test_one_flash_post_and_content_free_conservative_usage(self):
        result = self.send({**PAYLOAD, "model": "some-other-model", "thinking": {"type": "enabled"}})
        self.assertIs(result, self.response)
        self.post.assert_called_once()
        args, kwargs = self.post.call_args
        self.assertEqual(args, ("https://api.deepseek.com/chat/completions",))
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"]["model"], "deepseek-flash")
        self.assertEqual(kwargs["json"]["thinking"], {"type": "disabled"})
        ledger = self.store.ledger()
        self.assertEqual(ledger, {"day": DAY, "settled": 240, "pending": {}})
        summary = (self.tmp / "summary").read_text()
        self.assertIn(DAY, summary)
        self.assertIn("0.000240", summary)
        self.assertIn("peak, no discounts", summary)
        self.assertIn("off-peak ¥0.000027 / peak ¥0.000054", summary)
        self.assertIn("1.90", summary)
        event, = (self.tmp / "usage").rglob("*.json")
        self.assertEqual(json.loads(event.read_text())["usage"]["prompt_tokens"], 100)
        for raw in (event.read_text(), summary, json.dumps(ledger)):
            self.assertNotIn("private", raw)
            self.assertNotIn("fixture-secret", raw)

    def test_concurrent_workflows_and_reruns_share_cap_including_unknown_usage(self):
        self.assertEqual(budget.DAILY_LIMIT, 1_900_000)
        self.body.pop("usage")
        budget._update(self.store, "fixture-bucket", DAY, "prior", budget.DAILY_LIMIT - 2 * self.quote)
        barrier = Barrier(8)
        def compete(_):
            barrier.wait(timeout=5)
            try:
                self.send()
                return True
            except budget.MarketBudgetUnavailable:
                return False
        with ThreadPoolExecutor(8) as workers:
            self.assertEqual(sum(workers.map(compete, range(8))), 2)
        with patch.dict(os.environ, {"GITHUB_RUN_ATTEMPT": "2", "GITHUB_RUN_ID": "123"}):
            with self.assertRaises(budget.MarketBudgetUnavailable):
                self.send()
        self.assertEqual(sum(self.store.ledger()["pending"].values()), budget.DAILY_LIMIT)
        self.assertEqual(self.post.call_count, 2)

    def test_timeout_redirect_and_inconsistent_receipts_hold_full_quote(self):
        self.post.side_effect = requests.Timeout("unknown outcome")
        with self.assertRaises(requests.Timeout):
            self.send()
        self.post.side_effect = None
        self.response.status_code = 307
        self.send()
        self.response.status_code = 200
        self.body["usage"]["total_tokens"] = 1
        self.send()
        self.assertEqual(self.post.call_count, 3)
        self.assertEqual(list(self.store.ledger()["pending"].values()), [self.quote] * 3)

    def test_terminal_account_error_stops_future_posts_and_reservations(self):
        for status, code in [(401, ""), (402, ""), (403, ""), (200, "insufficient_balance"),
                             (200, "invalid_api_key"), (200, "authentication_failed")]:
            with self.subTest(status=status, code=code), patch.object(budget, "_account_paused", Event()):
                self.client.reset_mock()
                self.post.reset_mock()
                self.response.status_code = status
                self.response.json.return_value = {"error": {"code": code}}
                if status == 200:
                    with self.assertRaises(DeepSeekResponseError):
                        self.send()
                else:
                    self.assertIs(self.send(), self.response)
                with self.assertRaisesRegex(budget.MarketBudgetUnavailable, "account paused"):
                    self.send()
                self.client.assert_called_once()
                self.post.assert_called_once()

    def test_unreadable_ledger_and_uncertain_reservation_never_submit(self):
        self.store.lose_ack_on = 1
        with self.assertRaises(budget.MarketBudgetUnavailable):
            self.send()
        self.assertEqual(sum(self.store.ledger()["pending"].values()), self.quote)
        budget._account_paused.clear()
        key, = self.store.objects
        self.store.objects[key] = (json.dumps({"day": DAY, "settled": -1, "pending": {}}).encode(), "2")
        with self.assertRaises(budget.MarketBudgetUnavailable):
            self.send()
        with patch.object(self.store, "get_object", side_effect=StoreError("AccessDenied")):
            with self.assertRaises(budget.MarketBudgetUnavailable):
                self.send()
        self.post.assert_not_called()

    def test_store_timeout_pauses_sections_in_same_process(self):
        with patch.object(self.store, "get_object", side_effect=TimeoutError()) as read:
            for _ in range(4):
                with self.assertRaises(budget.MarketBudgetUnavailable):
                    self.send()
            read.assert_called_once()
        self.post.assert_not_called()

    def test_lost_settlement_ack_does_not_discard_paid_response(self):
        self.store.lose_ack_on = 2
        self.assertIs(self.send(), self.response)
        self.post.assert_called_once()
        self.assertEqual(self.store.ledger()["settled"], 240)

    def test_closed_prior_day_rollover_before_and_after_dispatch(self):
        self.clock.return_value = "2026-12-12"
        with self.assertRaises(budget.MarketBudgetUnavailable):
            self.send()
        tomorrow = "2026-12-14"
        self.clock.side_effect = [DAY, tomorrow]
        with self.assertRaises(budget.MarketBudgetUnavailable):
            self.send()
        self.post.assert_not_called()
        self.clock.side_effect = None
        self.clock.return_value = tomorrow
        def crossing_midnight(*args, **kwargs):
            self.clock.return_value = "2026-12-15"
            return self.response
        self.post.side_effect = crossing_midnight
        self.send()
        self.assertEqual(self.store.ledger(tomorrow)["settled"], 240)
        self.assertEqual(len(self.store.objects), 2)
        self.post.side_effect = None
        self.send()
        self.assertEqual(self.store.ledger("2026-12-15")["settled"], 240)

    def test_beijing_time_determines_day_not_issue_date(self):
        with patch.object(budget, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 15)
            self.assertEqual(_beijing_day(), "2026-12-15")
            self.assertEqual(clock.now.call_args.args[0].utcoffset(None), timedelta(hours=8))

    def test_unbounded_or_non_text_payloads_denied_without_posting(self):
        for extra in [{"max_tokens": True}, {"max_tokens": 0}, {"max_tokens": 1_000_000},
                      {"messages": [{"role": "user", "content": []}]}, {"n": 2}, {"tools": []}]:
            with self.subTest(extra=extra), self.assertRaises(budget.MarketBudgetUnavailable):
                self.send({**PAYLOAD, **extra})
        self.post.assert_not_called()


if __name__ == "__main__":
    unittest.main()
