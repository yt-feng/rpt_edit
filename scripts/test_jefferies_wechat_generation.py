"""Keep excluded research usable as a source and translated PDF, with no WeChat edition."""
from argparse import Namespace
from contextlib import ExitStack
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import archive_institution_translations as archive
import build_portal_translated_reports as portal
import kc_commentary
import pdf_to_xhs_batch as daily
from wechat_generation_result import valid_wechat_skip
from wechat_jefferies import SKIP_REASON


class WeChatGenerationPolicy(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = self.root / "xhs_notes" / "institutions" / "261209" / "survey"
        self.source.mkdir(parents=True)
        self.args = Namespace(wechat_prompt_chars=500, wechat_length=800, model="test",
                              max_images_per_report=1, deepseek_base_url="unused")
        self.raw = "The producer survey covers 105 businesses. Delivery times rose in the third quarter.\n"
        self.clean = "# 新订单\n\n国内交付周期略有延长，受访的生产商增加了下一季度的订单。\n"

    def test_pdf_source_skips_editorial_calls_even_for_mentions_outside_excerpt(self):
        text = self.raw * 200 + "来源：杰富瑞研究。"
        (self.source / "source_mineru.md").write_text(text)
        (self.source / "note.md").write_text("已生成的小红书笔记")
        for name in ("wechat_article.md", "wechat_article_en.md", "prompt_for_wechat.md"):
            (self.source / name).write_text("旧的临时文件")
        status = {"source_pdf": "survey.pdf", "wechat_article": "wechat_article.md"}
        with patch.object(daily, "safe_generate_text") as body, patch.object(daily, "wechat_title_from_filename") as title:
            daily.generate_wechat_article(self.source, "survey.pdf", text, self.args, status)
        body.assert_not_called()
        title.assert_not_called()
        self.assertTrue(valid_wechat_skip(self.source, status))
        self.assertEqual((self.source / "source_mineru.md").read_text(), text)
        self.assertEqual((self.source / "note.md").read_text(), "已生成的小红书笔记")

    def test_pdf_rechecks_body_title_and_commentary_with_source_bound_evidence(self):
        (self.source / "source_mineru.md").write_text(self.raw)
        for stage in ("generated_wechat_body", "generated_wechat_title", "wechat_commentary"):
            with self.subTest(stage=stage), ExitStack() as mocks:
                body = self.clean + ("Jefferies" if stage == "generated_wechat_body" else "")
                headline = "杰富瑞：季度调查" if stage == "generated_wechat_title" else "生产商订单"
                mocks.enter_context(patch.object(daily, "safe_generate_text", return_value=body))
                mocks.enter_context(patch.object(daily, "wechat_title_from_filename", return_value=(headline, {})))
                mocks.enter_context(patch.object(daily, "ensure_publishable_neutral_title", return_value=(headline, [])))
                mocks.enter_context(patch.object(kc_commentary, "enrich_kc_commentary", return_value=body + "\n杰富瑞认为"))
                status = {"source_pdf": "Survey.pdf"}
                daily.generate_wechat_article(self.source, "Survey.pdf", self.raw, self.args, status)
                self.assertEqual(status["wechat_skip_evidence"]["field"], stage)
                self.assertTrue(valid_wechat_skip(self.source, status))

    def test_translation_and_pdf_archive_remain_complete_without_any_wechat_generation(self):
        # Input data omitted from editorial excerpts must still trigger the exclusion.
        text = self.raw + "\n## References\n\nJefferies Research."
        (self.source / "source_mineru.md").write_text(text)
        (self.source / "status.json").write_text(json.dumps({"source_pdf": "WorldBank-survey.pdf"}))
        output = self.root / "institutions" / "261209"
        engine = Mock(model_id="offline")
        engine.translate_markdown.return_value = self.clean
        with patch.object(portal, "offline_translator", return_value=engine), \
                patch.object(portal, "wechat_title_from_filename") as title, \
                patch.object(portal, "write_wechat_edition") as edition, \
                patch.object(kc_commentary, "enrich_kc_commentary") as enrich, \
                patch.object(portal, "render_pdf", side_effect=lambda md, fig, file, title: file.write_bytes(b"%PDF-1.7 test")):
            result = portal.process_report(self.source, output, 1, self.args)
        edition.assert_not_called()
        title.assert_not_called()
        enrich.assert_not_called()
        self.assertEqual(result["wechat_skip_reason"], SKIP_REASON)
        self.assertEqual(result["wechat_skip_evidence"]["source_sha256"], hashlib.sha256(text.encode()).hexdigest())
        self.assertNotIn("wechat_edition_files", result)
        directory = Path(result["output_dir"])
        self.assertFalse((directory / "wechat_article.md").exists())
        self.assertEqual((directory / "translated.md").read_text(), self.clean)
        (output / "translation_summary.json").write_text(json.dumps(
            {"date_folder": "261209", "successful_count": 1, "reports": [result]}))
        with patch.object(archive, "upload_directory") as upload:
            self.assertTrue(archive.retain_pdfs(output, "1", "1").endswith("translated.tar.gz"))
            upload.assert_called_once()
            (directory / "translated.md").write_text("changed")
            with self.assertRaisesRegex(ValueError, "differs"):
                archive.retain_pdfs(output, "1", "2")

    def test_translation_checks_new_external_comment_without_retranslating_the_pdf(self):
        (self.source / "source_mineru.md").write_text(self.raw)
        engine = Mock(model_id="offline")
        engine.translate_markdown.return_value = self.clean
        with patch.object(portal, "offline_translator", return_value=engine), \
                patch.object(portal, "wechat_title_from_filename", return_value=("季度调查", {})), \
                patch.object(kc_commentary, "enrich_kc_commentary", side_effect=lambda text, **kw: text + "\n富瑞证券"), \
                patch.object(portal, "write_wechat_edition") as edition, \
                patch.object(portal, "render_pdf", side_effect=lambda md, fig, file, title: file.write_bytes(b"%PDF")):
            result = portal.process_report(self.source, self.root / "out", 1, self.args)
        self.assertEqual(result["wechat_skip_evidence"]["field"], "wechat_commentary")
        self.assertEqual(Path(result["pdf_path"]).read_bytes(), b"%PDF")
        self.assertEqual((Path(result["output_dir"]) / "translated.md").read_text(), self.clean)
        engine.translate_markdown.assert_called_once()
        edition.assert_not_called()


if __name__ == "__main__":
    unittest.main()
