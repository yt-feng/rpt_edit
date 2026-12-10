import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image
import preview_reading_flash as flash
import reading_proof_copyedit as provenance


class FlashReading(unittest.TestCase):
    def test_single_budgeted_multimodal_request_replays_exactly(self):
        report = "# 需求\n2026年产能同比增长12%，当年出货量取决于客户排期。"
        response = json.dumps(dict(title="示例：产能扩大，交货仍要等", opening=["导语"],
                             sections=[dict(heading=s, paragraphs=[s+"的变化"]) for s in ["订单", "产能", "毛利", "价格"]],
                             figure_sections=[1]), ensure_ascii=False)
        article = flash.to_markdown(response, 1)
        meta = dict(report="行业预测", as_of="2026-12-10", domains=[], author="Mia", institution="示例")
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            out = base / "review"
            img = base / "fig.png"
            Image.new("RGB", (300, 250), color="blue").save(img)
            with patch.object(flash.writer, "OUT", out), patch.object(flash.writer, "CALLS", []), patch.dict(
                os.environ, DEEPSEEK_API_KEY="test"
            ), patch.object(flash.mineru, "load", return_value=(report, [dict(path=img, context="Figure 2: 2026 capacity and production")])), patch.object(
                flash.writer.requests, "post"
            ) as post:
                post.return_value.json.return_value = dict(model="deepseek-flash", status="completed",
                    usage=dict(input_tokens=300, output_tokens=80),
                    output=[dict(type="message", content=[dict(type="output_text", text=response)])])
                flash.run(base, meta)
                post.assert_called_once()
                payload = post.call_args.kwargs["json"]
                self.assertEqual((payload["model"], payload["reasoning"], payload["max_output_tokens"]),
                                 ("deepseek-flash", {"effort": "none"}, 5500))
                self.assertTrue(payload["text"]["format"]["strict"])
                self.assertEqual(payload["input"][0]["content"][1]["type"], "input_image")
                self.assertEqual(provenance.verify(out), article)
                self.assertEqual(json.loads((out / "usage.json").read_text())["pro_calls"], 0)
