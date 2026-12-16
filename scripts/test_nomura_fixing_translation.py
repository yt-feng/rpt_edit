"""Daily translations must remain complete for original Nomura fixing reports."""
from argparse import Namespace
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import build_portal_translated_reports as portal
import push_portal_translated_to_wechat_drafts as drafts
from sensitive_content_guard import (
    NOMURA_WECHAT_SKIP_REASON, is_nomura_fixing_translation, nomura_fixing_title_match,
)


class NomuraFixingTranslation(unittest.TestCase):
    def test_excluded_source_still_produces_a_full_translation_without_a_wechat_edition(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = root / "xhs_notes/dropbox/261215/shard_0/report_0033_71c23b15c376"
        source.mkdir(parents=True)
        original = "The USD CNY fix model includes the full set of observations.\n"
        (source / "source_mineru.md").write_text(original)
        title = "33-Nomura-USD CNY fix model：Projection： 6.6948-261215"
        status = {"source_pdf": title + ".pdf",
                  "wechat_flash_guard": {"state": "blocked", "reason": NOMURA_WECHAT_SKIP_REASON}}
        (source / "status.json").write_text(json.dumps(status))
        (source / "wechat_flash.json").write_text("retained")
        output = root / "out"
        stale = output / ("33-" + portal.slug(source.name))
        stale.mkdir(parents=True)
        for name in ("wechat_article.md", "wechat_flash.json"):
            (stale / name).write_text("previous run")
        engine = Mock(model_id="offline")
        engine.translate_markdown.return_value = "# 原文译稿\n\n模型包含全部观测数据。\n"
        with patch.dict(os.environ, WECHAT_FLASH_READING="1"), \
                patch.object(portal, "offline_translator", return_value=engine), \
                patch("wechat_flash_producer.reading") as reading, \
                patch.object(portal, "render_pdf", side_effect=lambda text, figures, path, title:
                             path.write_bytes(b"%PDF-1.7 test")) as renderer:
            result = portal.process_report(source, output, 33, Namespace(max_images_per_report=1, offline_only=True))
        reading.assert_not_called()
        engine.translate_markdown.assert_called_once()
        self.assertEqual(renderer.call_args.args[0], engine.translate_markdown.return_value)
        self.assertEqual(result["global_index"], 33)
        self.assertEqual(Path(result["pdf_path"]).read_bytes(), b"%PDF-1.7 test")
        self.assertEqual(result["wechat_skip_reason"], NOMURA_WECHAT_SKIP_REASON)
        self.assertEqual(result["wechat_skip_evidence"]["source_sha256"], hashlib.sha256(original.encode()).hexdigest())
        self.assertEqual((stale / "translated.md").read_text(), engine.translate_markdown.return_value)
        self.assertFalse((stale / "wechat_article.md").exists())
        self.assertFalse((stale / "wechat_flash.json").exists())
        self.assertEqual((source / "wechat_flash.json").read_text(), "retained")
        self.assertEqual(json.loads((source / "status.json").read_bytes()), status)
        metadata = drafts.translated_article_title_metadata(stale)
        self.assertEqual(drafts.hard_blocked_portal_title_record(metadata)["skip_reason"], NOMURA_WECHAT_SKIP_REASON)

    def test_only_an_identified_nomura_fixing_title_qualifies(self):
        self.assertTrue(nomura_fixing_title_match("野村：人民币中间价模型"))
        self.assertTrue(nomura_fixing_title_match("USD/CNY fixing", "Nomura"))
        self.assertFalse(nomura_fixing_title_match("Nomura Japan semiconductor outlook"))
        self.assertFalse(nomura_fixing_title_match("USD CNY fixing"))
        self.assertFalse(nomura_fixing_title_match("Nomura USD CNY fixing", "Other Bank"))
        self.assertFalse(is_nomura_fixing_translation({"wechat_skip_reason": NOMURA_WECHAT_SKIP_REASON}))
        self.assertFalse(is_nomura_fixing_translation({"source_title": "Nomura USD CNY fixing"}))


if __name__ == "__main__":
    unittest.main()
