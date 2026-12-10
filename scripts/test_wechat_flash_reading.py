from concurrent.futures import ThreadPoolExecutor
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


if __name__ == "__main__":
    unittest.main()
