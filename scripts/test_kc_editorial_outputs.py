"""Exercise dated source generation, translation, WeChat selection and render limits."""
import json
from datetime import date
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import build_portal_translated_reports as reports
import kc_commentary
import finalize_outputs
import sensitive_content_guard as guard
import package_publish_ready_outputs as packaging
import pdf_to_xhs_batch as daily
import push_portal_translated_to_wechat_drafts as wechat
from wechat_editorial_output import edition_for_report, translated_wechat_markdown


TITLE = "世界银行：企业出口产品交付周期出现变化"
ORIGINAL = ("# Trade survey\n\nJane Smith\n\n## Executive Summary\n\n"
            "Producers reported a change in delivery times across the sampled ports.\n\n"
            "| Month | Shipments |\n| --- | --- |\n| May | 12 |\n\n"
            "## References\n\nSmith, Jane. Working paper with underlying source.\n")
LINK = "https://www.wipo.int/publications/patent-indicators-2026"
COMMENT = "> **KC评论：** 首先应分开比较交付周期和需求量，两者可能受到不同因素影响。结合各港口的交付时间，可以检验这一解释是否适用于其他港口。"
REF = "（外部参照：[世界知识产权组织《指标》](" + LINK + ")）"


class EditorialEditions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_scope_and_day_come_from_report_source_even_for_later_rerun(self):
        for scope in ("dropbox", "ark", "institutions", "consulting"):
            with self.subTest(scope=scope):
                self.assertEqual(edition_for_report(self.root / "xhs_notes" / scope / "261201/shard_0/Report"),
                                 date(2026, 12, 2 if scope == "dropbox" else 1))
        self.assertIsNone(edition_for_report(self.root / "unrelated/261202/Report"))

    def test_full_source_and_pdf_retain_attribution_and_tables_while_upload_gets_bound_article(self):
        source = self.root / "xhs_notes/institutions/261202/WorldBank-report"
        source.mkdir(parents=True)
        (source / "source_mineru.md").write_text(ORIGINAL)
        (source / "kc_editor_notes.md").write_text("private editor hypothesis")
        translated = ORIGINAL.replace("Trade survey", "贸易调查").replace("Executive Summary", "执行摘要").replace(
            "Producers reported a change in delivery times across the sampled ports.", "受访生产企业报告了样本港口产品交付时间的变化，各个港口之间仍有差异。")
        engine = Mock(model_id="test-translation")
        engine.translate_markdown.return_value = translated
        args = SimpleNamespace(max_images_per_report=2, model="test", title_refine=False,
                               deepseek_base_url="https://api.deepseek.com")
        def enrich(markdown, **kw):
            self.assertEqual(kw["report_dir"], source)
            self.assertIn("Jane Smith", kw["source_text"])
            self.assertNotIn("private editor", kw["source_text"])
            self.assertIn("受访生产企业", markdown)
            return markdown + "\n" + COMMENT + REF + "\n"
        with patch.object(reports, "offline_translator", return_value=engine), \
                patch.object(reports, "wechat_title_from_filename", return_value=(TITLE, {})), \
                patch.object(kc_commentary, "enrich_kc_commentary", side_effect=enrich), \
                patch.object(reports, "render_pdf") as render:
            result = reports.process_report(source, self.root / "outputs", 1, args)
        output = Path(result["output_dir"])
        for fact in ["Jane Smith", "| May | 12 |", "Working paper"]:
            self.assertIn(fact, (output / "source_clean.md").read_text())
        self.assertEqual(render.call_args.args[0], translated)
        self.assertEqual((output / "translated.md").read_text(), translated)
        self.assertNotIn("KC评论", render.call_args.args[0])
        self.assertIn(COMMENT, translated_wechat_markdown(output))
        self.assertEqual(wechat.translated_article_title_metadata(output)["raw_title"], TITLE)
        (output / "translated.md").write_text("other source")
        with self.assertRaisesRegex(ValueError, "changed after generation"):
            wechat.translated_article_title_metadata(output)
        for name in ("kc_editor_notes.md", "kc_commentary.json"):
            self.assertTrue(packaging.is_excluded_file(source / name, False))

    def test_daily_calls_after_title_before_binding_and_leaves_historical_input_alone(self):
        args = SimpleNamespace(wechat_prompt_template="fixture.md", model="local-test", deepseek_base_url="https://api.deepseek.com")
        base = "# " + TITLE + "\n\n企业在样本港口测量了交付周期和数量变化。\n"
        for folder, calls in (("261130", 0), ("261201", 1)):
            report = self.root / "xhs_notes/dropbox" / folder / "shard_0/fixture"
            report.mkdir(parents=True)
            (report / "source_mineru.md").write_text(ORIGINAL)
            status = {"source_pdf": "worldbank.pdf"}
            with patch.object(daily, "build_wechat_prompt", return_value="source prompt"), \
                    patch.object(daily, "safe_generate_text", return_value=base), \
                    patch.object(daily, "wechat_title_from_filename", return_value=(TITLE, {"selected_title": TITLE})), \
                    patch.object(kc_commentary, "enrich_kc_commentary", return_value=base + COMMENT + REF) as enrich:
                daily.generate_wechat_article(report, "worldbank.pdf", ORIGINAL, args, status)
            self.assertEqual(enrich.call_count, calls)
            self.assertEqual("KC评论" in (report / "wechat_article.md").read_text(), bool(calls))
            if calls:
                self.assertEqual(enrich.call_args.kwargs["edition_date"], date(2026, 12, 2))
                self.assertIn("wechat_editorial_binding", status)

    def test_reference_keeps_official_title_and_private_human_notes_remain_untouched(self):
        citation = REF.replace("指标", "投资指标与金融市场")
        line = COMMENT.replace("交付周期", "投资周期") + citation
        self.assertTrue(guard.apply_local_guard(line)[0].endswith(citation))
        self.assertTrue(guard.sanitize_wechat_stock_language(line)[0].endswith(citation))
        self.assertTrue(finalize_outputs.sanitize_text(line).endswith(citation))
        self.assertFalse(guard.should_process(Path("kc_editor_notes.md")))

    def test_long_source_keeps_comment_and_clickable_reference_within_visible_budget(self):
        body = "实际交付日期和预期存在差距。" * 80
        md = "# " + TITLE + "\n\n" + body + "\n\n" + COMMENT + REF + "\n\n" + body
        content, count, *_ = wechat.render_fitted_wechat_html(md, TITLE, wechat.BRAND, {}, [], "",
            wechat.BOTTOM_DISCLAIMER, "", "报告", 300, 16000, 20000, complete_comments=True)
        self.assertIn('href="' + LINK + '"', content)
        self.assertIn("是否适用于其他港口", content)
        actual = {"author": wechat.AUTHOR, "content": content}
        def check(markup):
            return wechat.wechat_editorial_contract_check({**actual, "content": markup}, actual)
        allowed = check(content.replace('<a href="' + LINK + '">', "<span>").replace("</a>", "</span>"))
        self.assertTrue(allowed["commentary_reference_href_stripped"])
        self.assertTrue(allowed["commentary_reference_matches"])
        self.assertTrue(allowed["commentary_text_matches"])
        self.assertFalse(check(content.replace(LINK, LINK + "-wrong"))["commentary_reference_matches"])
        self.assertFalse(check(content.replace("是否适用于其他港口", ""))["commentary_text_matches"])
        self.assertLessEqual(count, 300)
        self.assertLess(len(content), 16000)
        self.assertNotIn("<a ", wechat.portal_comment_html(COMMENT + REF.replace(LINK, "https://private.invalid/x")))
        self.assertNotIn("https://private", wechat.portal_comment_html(COMMENT + REF.replace(LINK, "https://private.invalid/x")))


if __name__ == "__main__":
    unittest.main()
