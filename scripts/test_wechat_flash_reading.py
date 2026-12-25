from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image

import wechat_flash_reading as reading


EXAMPLE = "# 高盛：库存见底，客户开始补单\n\n经销商在盘点库存。\n\n## 客户的新订单\n\n公司预计订单增长25%。\n\n## 两条生产线\n\n工厂预计毛利率15%。\n\n## 产能的约束\n\n产能120万台。"
USAGE = dict(input_tokens=2000, output_tokens=1000, input_tokens_details={"cached_tokens": 500})


def rejected(status=402, url=reading.RESPONSES_URL, body=b'{"error":{"message":"Insufficient Balance"}}'):
    response = reading.requests.Response()
    response.url = url
    response.status_code = status
    response._content = body
    return response


class DailyFlash(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.base = Path(td.name).resolve()
        self.kw = dict(source_text="订单增长25%。" * 30, source_title="订单调查", institution="高盛",
                       as_of="2026-12-10", figures=[], report_dir=self.base / "report", api_key="test")
        self.environment = patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="", READING_DAILY_CAPACITY="50")
        self.environment.start()
        self.addCleanup(self.environment.stop)

    def test_live_wire_format_without_network_and_exact_checksum(self):
        with patch.object(reading.requests, "post") as post:
            post.return_value.json.return_value = dict(
                id="resp-test", model="deepseek-flash", status="completed", usage=USAGE,
                output=[dict(type="message", content=[dict(type="output_text", text=EXAMPLE)])],
            )
            article = reading.generate_reading(**self.kw)
        post.assert_called_once()
        args = post.call_args
        self.assertEqual(args.args[0], "https://api.deepseek.com/responses")
        self.assertEqual(args.kwargs["json"]["model"], "deepseek-flash")
        self.assertEqual(args.kwargs["json"]["reasoning"]["effort"], "none")
        self.assertEqual(args.kwargs["json"]["max_output_tokens"], 5500)
        self.assertIn("本期机构名 高盛", args.kwargs["json"]["input"][0]["content"][0]["text"])
        self.assertEqual(article["markdown"], EXAMPLE + "\n")
        self.assertEqual(article["figures"], [])
        self.assertEqual(article["markdown_sha256"], hashlib.sha256(article["markdown"].encode()).hexdigest())
        self.assertEqual(article["usage"]["article_ceiling_cny"], "0.100")
        self.assertFalse(article["cached"])

    def test_shared_identity_reuses_one_call_with_original_figure_bytes(self):
        asset = self.base / "source.png"
        Image.new("RGB", (25, 25), color="green").save(asset)
        kwargs = dict(self.kw, figures=[dict(path=asset, context="Figure 1. Order growth 25%", token="SRC")],
                      source_id="a" * 64, cache_dir=self.base / "cache")

        def request(*args):
            time.sleep(.03)
            return EXAMPLE, USAGE

        dirs = [self.base / str(i) for i in range(5)]
        with patch.object(reading, "_respond", side_effect=request) as model, ThreadPoolExecutor(5) as pool:
            results = list(pool.map(lambda path: reading.generate_reading(**dict(kwargs, report_dir=path)), dirs))
        self.assertEqual(model.call_count, 1)
        self.assertEqual(sum(not r["cached"] for r in results), 1)
        for path, result in zip(dirs, results):
            row = result["figures"][0]
            self.assertEqual(row["token"], "[[FIG1]]")
            self.assertEqual(row["source_token"], "SRC")
            self.assertEqual((path / row["path"]).read_bytes(), asset.read_bytes())
            self.assertEqual(result["markdown"].count("[[FIG1]]"), 1)
            self.assertEqual(reading.load_receipt(path)["markdown_sha256"], result["markdown_sha256"])
        # A restored report, with its own figures and receipt, is sufficient even
        # after the original provider image is no longer present.
        asset.unlink()
        reused = reading.materialize_reading(dirs[0], self.base / "new", source_id="a" * 64)
        self.assertTrue(reused["cached"])
        self.assertEqual(reading.load_receipt(self.base / "new")["markdown"], results[0]["markdown"])

    def test_local_cache_integrity_and_source_binding(self):
        with patch.object(reading, "_respond", return_value=(EXAMPLE, USAGE)):
            result = reading.generate_reading(**self.kw)
        args = dict(self.kw, api_key="")
        self.assertTrue(reading.generate_reading(**args)["cached"])
        with self.assertRaises(ValueError):
            reading.generate_reading(**dict(args, source_text="another report"))
        receipt = self.kw["report_dir"] / reading.RECEIPT
        receipt.write_text(json.dumps(dict(result, markdown="wrong")))
        with self.assertRaises(ValueError):
            reading.generate_reading(**args)

    def test_ledger_reserves_before_charge_and_settles_once(self):
        import wechat_flash_ledger as ledger
        with patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="r2"), patch.object(
            ledger, "reserve", side_effect=ValueError("budget exhausted")
        ), patch.object(reading, "_respond") as model, patch.object(reading.evidence, "collect") as search:
            with self.assertRaisesRegex(ValueError, "budget exhausted"):
                reading.generate_reading(**self.kw)
            model.assert_not_called()
            search.assert_not_called()
        with patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="r2"), patch.object(
            ledger, "reserve", return_value="reserved"
        ) as reserve, patch.object(ledger, "settle") as settle, patch.object(reading, "_respond", return_value=(EXAMPLE, USAGE)):
            reading.generate_reading(**self.kw)
            reading.generate_reading(**dict(self.kw, api_key=""))
            reserve.assert_called_once()
            settle.assert_called_once()

    def test_failure_is_not_a_receipt(self):
        with patch.object(reading, "_respond", side_effect=RuntimeError("incomplete")), self.assertRaises(RuntimeError):
            reading.generate_reading(**self.kw)
        self.assertFalse((self.kw["report_dir"] / reading.RECEIPT).exists())

    def test_payment_rejection_settles_only_confirmed_tool_charges(self):
        import wechat_flash_ledger as ledger
        for attempts, cost in (
            ([], "0"),
            ([["search", 402]], "0"),
            ([["search", 200]], "0.005"),
            ([["search", 200], ["fetch", 402]], "0.005"),
            ([["search", 200], ["fetch", 200]], "0.010"),
        ):
            with self.subTest(attempts=attempts), patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="r2"), \
                    patch.object(ledger, "reserve", return_value="reserved") as reserve, \
                    patch.object(ledger, "settle") as settle, \
                    patch.object(reading.evidence, "collect", return_value=dict(documents=[], attempts=attempts)), \
                    patch.object(reading.requests, "post", return_value=rejected()) as post:
                with self.assertRaises(reading.requests.HTTPError) as caught:
                    reading.generate_reading(**self.kw)
                self.assertEqual(caught.exception.response.status_code, 402)
                self.assertEqual(reserve.call_args.args[1], Decimal("0.10"))
                post.assert_called_once()
                settle.assert_called_once_with("reserved", Decimal(cost))
                self.assertFalse((self.kw["report_dir"] / reading.RECEIPT).exists())

    def test_uncertain_charges_keep_full_reservation(self):
        import wechat_flash_ledger as ledger
        for attempts, result in (
            ([], reading.requests.Timeout()),
            ([], reading.requests.HTTPError()),
            ([], rejected(500)),
            ([], rejected(url="https://example.invalid/responses")),
            ([], rejected(body=b'{"usage":{"input_tokens":40}}')),
            ([["search", "ReadTimeout"]], rejected()),
            ([["search", 200], ["fetch", 503]], rejected()),
            ([["search", 200], ["search", "JSONDecodeError"]], rejected()),
        ):
            with self.subTest(attempts=attempts, result=result), patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="r2"), \
                    patch.object(ledger, "reserve", return_value="reserved"), patch.object(ledger, "settle") as settle, \
                    patch.object(reading.evidence, "collect", return_value=dict(documents=[], attempts=attempts)), \
                    patch.object(reading.requests, "post", side_effect=[result]) as post:
                with self.assertRaises(reading.requests.RequestException):
                    reading.generate_reading(**self.kw)
                post.assert_called_once()
                settle.assert_not_called()

    def test_settlement_failure_preserves_payment_rejection(self):
        import wechat_flash_ledger as ledger
        with patch.dict(os.environ, WECHAT_FLASH_DAILY_LEDGER="r2"), \
                patch.object(ledger, "reserve", return_value="reserved"), \
                patch.object(ledger, "settle", side_effect=RuntimeError("unavailable")) as settle, \
                patch.object(reading.requests, "post", return_value=rejected()) as post:
            with self.assertRaises(reading.requests.HTTPError) as caught:
                reading.generate_reading(**self.kw)
            self.assertEqual(caught.exception.response.status_code, 402)
            self.assertIn("Could not confirm Flash reservation settlement", caught.exception.__notes__)
            post.assert_called_once()
            settle.assert_called_once()


if __name__ == "__main__":
    unittest.main()
