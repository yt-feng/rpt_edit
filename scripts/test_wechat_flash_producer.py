import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import build_portal_translated_reports as portal
import pdf_to_xhs_batch as daily
import wechat_flash_producer as producer
from wechat_editorial_output import translated_wechat_markdown
from wechat_editorial_binding import read_bound_article


class DailyEntryPoints(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "xhs_notes/institutions/261210/WorldBank-shipping"
        self.source.mkdir(parents=True)
        self.original = "# Trade survey\n\n" + "Shipping times in the sample fell by two days. " * 45
        (self.source / "source_mineru.md").write_text(self.original)
        self.enterContext(patch.dict(os.environ, {"WECHAT_FLASH_READING": "1", "DEEPSEEK_API_KEY": "test"}))
        self.enterContext(patch.dict(os.environ, {"WECHAT_FLASH_DAILY_LEDGER": ""}))
        self.calls = self.enterContext(patch("wechat_flash_reading._respond", return_value=(
            "# 世界银行研报：同一条航线，交货时间差在哪？\n\n" + "\n\n".join(
                f"## 第{n}组港口\n\n" + ("这份调查记录了港口和工厂交货日期的差别。受访企业提到，不同港口等待装卸的时间相差两天。" * 9)
                for n in range(1, 6)), dict(prompt_tokens=3150, completion_tokens=2500, prompt_cache_hit_tokens=0))))
        self.enterContext(patch("wechat_flash_reading.evidence.collect", return_value=dict(documents=[], attempts=[])))
        self.engine = Mock(model_id="test-pdf-translator")
        self.engine.translate_markdown.return_value = "受访企业报告了港口交付时间的变化。\n"
        self.enterContext(patch.object(portal, "offline_translator", return_value=self.engine))
        self.enterContext(patch.object(portal, "render_pdf", side_effect=lambda md, fig, p, title: p.write_bytes(b"%PDF-test")))
        self.args = SimpleNamespace(max_images_per_report=3, model="dummy", deepseek_base_url="unused", title_refine=True)
        for target in ("wechat_title_from_filename", "generate_article_style_markdown"):
            self.enterContext(patch.object(portal, target, side_effect=AssertionError("legacy drafting called")))
        self.enterContext(patch("kc_commentary.enrich_kc_commentary", side_effect=AssertionError("extra completion")))

    def test_article_and_translation_reuse_one_flash_request(self):
        state = daily.generate_wechat_article(self.source, "WorldBank-shipping.pdf", self.original, self.args, {"source_pdf":"WorldBank-shipping.pdf"})
        (self.source / "status.json").write_text(json.dumps(state))
        self.assertEqual(state["wechat_title_source"], "deepseek_flash_reading")
        self.assertEqual(read_bound_article(self.source).title, state["wechat_title"])
        output = portal.process_report(self.source, self.root / "output", 1, self.args)
        self.assertEqual(output["wechat_flash_format"], state["wechat_flash_format"])
        dest = Path(output["output_dir"])
        self.assertEqual(translated_wechat_markdown(dest), (self.source / "wechat_article.md").read_text())
        self.assertNotEqual((dest / "wechat_article.md").read_bytes(), (dest / "translated.md").read_bytes())
        self.assertEqual(self.calls.call_count, 1)

    def test_old_advisory_is_reassessed_without_mutating_the_primary_package(self):
        state = {"original_pdf_sha256": hashlib.sha256(b"PDF").hexdigest()}
        daily.generate_wechat_article(self.source, "WorldBank-shipping.pdf", self.original, self.args, state)
        body = (self.source / "wechat_article.md").read_bytes()
        state["wechat_flash_guard"] = {"state": "blocked", "reason": "sensitive_api_hit",
                                       "markdown_sha256": hashlib.sha256(body).hexdigest()}
        frozen = json.dumps(state).encode()
        (self.source / "status.json").write_bytes(frozen)
        result = producer.reading(self.source, self.root / "copied", self.original, "", "", state, offline=True)
        self.assertEqual(body, result["markdown"].encode())
        self.assertEqual(frozen, (self.source / "status.json").read_bytes())
        self.calls.assert_called_once()

    def test_portal_can_originate_flash_and_denies_upstream_screening_failure(self):
        output = portal.process_report(self.source, self.root / "output", 1, self.args)
        self.assertEqual(output["wechat_title_source"], "deepseek_flash_reading")
        state = {"wechat_flash_guard": {"state": "blocked"}}
        with self.assertRaisesRegex(ValueError, "screening"):
            producer.reading(self.source, self.root / "other", self.original, "source", None, state)
        self.calls.assert_called_once()


if __name__ == "__main__":
    unittest.main()
