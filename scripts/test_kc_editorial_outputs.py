"""Exercise dated source generation, translation, WeChat selection and render limits."""
import hashlib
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
from wechat_editorial_output import edition_for_report, original_report_url, original_report_urls, translated_wechat_markdown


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

    def test_original_link_is_bound_to_pdf_name_and_bytes_or_ark_feed_metadata(self):
        manifest = self.root / "manifest.json"
        source = "https://www.oecd.org/en/publications/industrial-survey.html"
        row = dict(local_filename="OECD_test.pdf", sha256="e" * 64, source_page_url=source)
        status = dict(source_pdf="0005-OECD_test.pdf", original_pdf_sha256="e" * 64)
        manifest.write_text(json.dumps({"downloaded": [row]}))
        links = original_report_urls(manifest)
        self.assertEqual(original_report_url(status, links), source)
        self.assertEqual(original_report_url({**status, "original_pdf_sha256": "f" * 64}, links), "")
        self.assertEqual(original_report_url({**status, "source_pdf": "wrong.pdf"}, links), "")
        self.assertEqual(original_report_url(dict(source="ark_invest_feed", source_url="https://www.ark-invest.com/articles/a")),
                         "https://www.ark-invest.com/articles/a")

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
        args = SimpleNamespace(wechat_prompt_template="fixture.md", wechat_prompt_chars=12000, wechat_length=900, model="local-test", deepseek_base_url="https://api.deepseek.com")
        base = "# " + TITLE + "\n\n企业在样本港口测量了交付周期和数量变化。\n"
        for folder, calls in (("261130", 0), ("261201", 1)):
            report = self.root / "xhs_notes/dropbox" / folder / "shard_0/fixture"
            report.mkdir(parents=True)
            (report / "source_mineru.md").write_text(ORIGINAL)
            status = {"source_pdf": "worldbank.pdf"}
            with patch.object(daily, "build_wechat_prompt", return_value="source prompt"), \
                    patch.object(daily, "safe_generate_text", return_value=base + "\n> **KC评论：** 无根据的追加判断。\n") as generate, \
                    patch.object(daily, "wechat_title_from_filename", return_value=(TITLE, {"selected_title": TITLE})), \
                    patch.object(kc_commentary, "enrich_kc_commentary", return_value=base + COMMENT + REF) as enrich:
                daily.generate_wechat_article(report, "worldbank.pdf", ORIGINAL, args, status)
            self.assertEqual(enrich.call_count, calls)
            if calls:
                self.assertIn("币种、单位、分母", generate.call_args.args[0])
                self.assertIn("只输出译摘", generate.call_args.kwargs["system_content"])
                self.assertIn("原文译摘", enrich.call_args.args[0])
                self.assertNotIn("无根据", enrich.call_args.args[0])
                self.assertEqual(enrich.call_args.kwargs["edition_date"], date(2026, 12, 2))
                self.assertIn("wechat_editorial_binding", status)
                self.assertEqual(status["wechat_source_excerpt_edition"], "2026-12-02")
                self.assertNotIn("kc_commentary_edition", status)
            else:
                self.assertEqual(generate.call_args.args[0], "source prompt")
                self.assertNotIn("wechat_source_excerpt_edition", status)

    def test_verified_reuse_requires_the_report_source_edition_and_accepted_commentary(self):
        from wechat_editorial_output import completed_commentary
        day = date(2026, 12, 2)
        source = self.root / "xhs_notes/dropbox/261201/shard_0/report"
        source.mkdir(parents=True)
        (source / "source_mineru.md").write_text(ORIGINAL)
        title = TITLE
        body = "# " + title + "\n\n**世界银行原文译摘**　样本比较了货物运输和实际交付时间。\n"
        corrected = body + "\n" + COMMENT + "\n"
        digest = hashlib.sha256(corrected.encode()).hexdigest()
        receipt = source / "kc_commentary.json"
        st = source / "status.json"
        engine = Mock(model_id="mock")
        engine.translate_markdown.return_value = "# 调查\n\n源文提供了与交付日期相关的调查数据，各个港口之间仍有差异。\n"
        args = SimpleNamespace(max_images_per_report=2, model="model", title_refine=False,
                               deepseek_base_url="https://api.deepseek.com")
        for variant in ("legacy_body", "failed", "accepted"):
            with self.subTest(variant=variant):
                meta = {"source_pdf": "test.pdf"}
                if variant != "legacy_body":
                    meta["wechat_source_excerpt_edition"] = day.isoformat()
                if variant == "accepted":
                    meta["kc_commentary_edition"] = day.isoformat()
                st.write_text(json.dumps(meta))
                receipt.write_text(json.dumps({"edition_date": day.isoformat(), "as_of": "2026-12-01",
                                               "status": "report_only" if variant == "accepted" else "original_comment_retained",
                                               "output_sha256": digest}))
                self.assertEqual(completed_commentary(source, corrected, day), variant == "accepted")
                self.assertFalse(completed_commentary(source, corrected + "changed", day))
                self.assertFalse(completed_commentary(source, corrected, date(2026, 12, 1)))
                old = "# " + title + "\n\n无依据的旧编辑推断。\n" if variant == "legacy_body" else corrected if variant == "accepted" else body
                bound = SimpleNamespace(title=title, decision={}, binding={}, model="model")
                with patch.object(reports, "reusable_upstream_editorial", return_value=(old, bound)), \
                        patch.object(reports, "offline_translator", return_value=engine), \
                        patch.object(reports, "render_pdf"), \
                        patch.object(kc_commentary, "enrich_kc_commentary", side_effect=lambda text, **kw: text + "\n" + COMMENT) as call:
                    result = reports.process_report(source, self.root / "out", 1, args)
                self.assertEqual(call.call_count, int(variant != "accepted"))
                self.assertNotIn("无依据", translated_wechat_markdown(Path(result["output_dir"])))
                self.assertIn("原文译摘", translated_wechat_markdown(Path(result["output_dir"])))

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
