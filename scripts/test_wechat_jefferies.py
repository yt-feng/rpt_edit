import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import postprocess_podcast as post
import push_portal_translated_to_wechat_drafts as portal
import push_xhs_notes_to_wechat_drafts as xhs
from wechat_jefferies import SKIP_REASON, draft_article_reason, jefferies_wechat_report_reason


class WeChatJefferiesTest(unittest.TestCase):
    def test_names_and_unrelated_names(self):
        for value in ("JEF-Global.pdf", "04_jef_energy.pdf", "由ＪＥＦＦＥＲＩＥＳ撰写", "据杰富瑞统计", "傑富瑞",
                      "富瑞集團", "富瑞表示", "大行评级｜富瑞：订单回升", "据富瑞，需求改善", "Jeffe\u200bries", "JEFFERIES LLC", "富瑞：芯片研究", "Jefferies&#39; research"):
            with self.subTest(value=value):
                self.assertEqual(SKIP_REASON, jefferies_wechat_report_reason(value))
        for value in ("Jefferson", "Jeffrey", "JEFX", "富瑞特装", "AJEF", "GS-科技研究"):
            with self.subTest(value=value):
                self.assertIsNone(jefferies_wechat_report_reason(value))

    def test_payload_fields_and_api_guard(self):
        self.assertIsNone(draft_article_reason({"title": "Good", "thumb_media_id": "JEF-01"}))
        client = Mock()
        with self.assertRaisesRegex(portal.WeChatError, SKIP_REASON):
            portal.add_draft(client, "test", [{"title": "中性标题", "content": "<p>来源 Je<span>fferies</span></p>"}], 10)
        client.post.assert_not_called()

    def test_legacy_inputs_checked_beyond_heading_and_excerpt(self):
        for first, second in ((xhs.xhs_article_title_metadata, xhs.hard_blocked_xhs_title_record),
                              (portal.translated_article_title_metadata, portal.hard_blocked_portal_title_record)):
            with self.subTest(uploader=first.__name__), tempfile.TemporaryDirectory() as temp:
                directory = Path(temp) / "UBS-半导体研究"
                directory.mkdir()
                for name in ("wechat_article.md", "translated.md"):
                    (directory / name).write_text("# 瑞银：半导体设备订单\n\n设备订单回升。")
                clean = first(directory)
                self.assertIsNone(second(clean))
                for file in ("source_mineru.md", "source_ocr.md", "source_clean.md", "translated.md", "wechat_article.md"):
                    path = directory / file
                    before = path.read_text() if path.exists() else None
                    path.write_text("订单持续。"*1200 + "来源：杰富瑞。")
                    skip = second(first(directory))
                    self.assertEqual(SKIP_REASON, skip["skip_reason"])
                    self.assertNotIn("订单持续。", json.dumps(skip, ensure_ascii=False))
                    if before is not None:
                        path.write_text(before)
                    else:
                        path.unlink()

    def test_new_article_free_skip_is_counted_separately_without_api_or_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "source/261209/shard_0/01-JEF-tech"
            report.mkdir(parents=True)
            raw = b"Jefferies Research"
            (report / "source_mineru.md").write_bytes(raw)
            (report / "status.json").write_text(json.dumps({"source_pdf": "JEF-tech.pdf", "wechat_skip_reason": SKIP_REASON,
                "wechat_skip_evidence": {"field": "source", "matched_text": "JEF", "source_sha256": hashlib.sha256(raw).hexdigest()}}))
            argv = ["upload", "--dropbox-output-root", str(root / "source"), "--date-folder", "261209",
                    "--output-root", str(root / "out"), "--expected-source-count", "1", "--dry-run"]
            with patch.object(sys, "argv", argv), patch.object(xhs, "requests") as network, \
                    patch.object(xhs, "build_article") as build, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(0, xhs.main())
            network.Session.assert_not_called()
            build.assert_not_called()
            summary = json.loads((root / "out/261209/wechat_draft_summary.json").read_bytes())
            self.assertEqual(("skipped_title_policy", 1, 0, 0), (summary["status"], summary["skipped_title_policy_count"],
                                                                  summary["selected_count"], summary["draft_count"]))
            self.assertFalse((report / "wechat_article.md").exists())

    def test_english_article_does_not_run_or_write_for_an_excluded_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            (directory / "source_mineru.md").write_text("In the Jefferies survey")
            args = post.build_arg_parser().parse_args(["--generate-english-article", "true", "--generate-podcast", "false"])
            with patch.object(post, "call_deepseek") as generate:
                status = post.process_item(directory, args)
            self.assertEqual(SKIP_REASON, status["wechat_en_skip_reason"])
            generate.assert_not_called()
            self.assertFalse((directory / "wechat_article_en.md").exists())


if __name__ == "__main__":
    unittest.main()
