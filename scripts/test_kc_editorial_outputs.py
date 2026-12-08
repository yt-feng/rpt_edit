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
                patch.object(reports, "render_pdf", side_effect=lambda md, figs, path, title: path.write_bytes(b"%PDF-test translation")) as render:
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

    def test_private_pdf_archive_survives_handoff_cleanup_with_exact_translated_bytes_and_titles(self):
        from archive_institution_translations import retain_pdfs
        from private_workflow_handoff import download_directory, upload_directory
        from fitz import open as open_pdf
        with open_pdf() as document:
            document.new_page().insert_text((50, 50), "Translated PDF, May shipments: 12")
            rendered = document.tobytes()
        pdf_hash = hashlib.sha256(rendered).hexdigest()
        name = "portal_translated_report_01.pdf"
        for scope in ("consulting", "institutions"):
            root = self.root / scope / "261202"
            report = root / "01-report"
            report.mkdir(parents=True)
            pdf = report / name
            pdf.write_bytes(rendered)
            (report / "original.pdf").write_bytes(b"Original")
            (report / "kc_editor_notes.md").write_text("private")
            meta = dict(global_index=1, title=TITLE, source_title="Trade survey",
                        pdf=name, translated_pdf_sha256=pdf_hash, wechat_edition_files={"translated.md": "b" * 64})
            (report / "translation_status.json").write_text(json.dumps(meta))
            (root / "translation_summary.json").write_text(json.dumps(dict(date_folder="261202", successful_count=1,
                reports=[dict(meta, output_dir=str(report))])))
            payload = self.root / "retained.tar.gz"
            client = Mock()
            def save(path, bucket, key, ExtraArgs):
                payload.write_bytes(Path(path).read_bytes())
                client.head_object.return_value = {"ContentLength": payload.stat().st_size, "Metadata": ExtraArgs["Metadata"]}
            client.upload_file.side_effect = save
            client.download_file.side_effect = lambda bucket, key, path: Path(path).write_bytes(payload.read_bytes())
            def store(directory, key, **options):
                self.assertTrue(options["include_translated_pdfs"])
                upload_directory(directory, key, client=client, bucket="private-test", **options)
            with patch("archive_institution_translations.upload_directory", side_effect=store):
                key = retain_pdfs(root, "123", "2")
                self.assertEqual(key, f"_private-report-translations/{scope}/261202/123/attempt-2/translated.tar.gz")
                restored = self.root / "download"
                download_directory(key, restored, client=client, bucket="private-test")
                self.assertEqual({p.relative_to(restored).as_posix() for p in restored.rglob("*") if p.is_file()},
                                 {"index.json", "01/translation_status.json", "01/" + name})
                index = json.loads((restored / "index.json").read_bytes())
                self.assertEqual(index["edition_date"], "2026-12-02")
                item, = index["reports"]
                self.assertEqual((item["title"], item["source_title"], item["sha256"]), (TITLE, "Trade survey", pdf_hash))
                with open_pdf(restored / item["pdf"]) as decoded:
                    self.assertIn("May shipments: 12", decoded[0].get_text())
                pdf.write_bytes(b"replaced with another PDF")
                with self.assertRaisesRegex(ValueError, "differs from translated renderer"):
                    retain_pdfs(root, "123", "3")
            with self.assertRaisesRegex(ValueError, "edition or run"):
                retain_pdfs(root.with_name("261201"), "123", "1")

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

    def test_source_lead_is_the_share_digest_and_commentary_stays_separate(self):
        from wechat_editorial_output import reading_prompt, attributed_excerpt
        lead = "锂价从每公斤29美元降至13美元。生产商说，储能订单依然稳定。"
        prompt = reading_prompt(ORIGINAL, TITLE, "德意志银行", 1200)
        self.assertIn("约 600 字", prompt)
        self.assertIn("约 400 字", reading_prompt(ORIGINAL, TITLE, "德意志银行", 400))
        self.assertIn("第一屏", prompt)
        self.assertIn("独有的一组证据", prompt)
        self.assertIn("原文明确给出图表编号", prompt)
        body = attributed_excerpt("# 德意志银行：年度锂业会议讨论供需变化\n\n" + lead + "\n\n" + COMMENT, "德意志银行")
        self.assertEqual(wechat.digest_from_markdown(body), lead)
        self.assertNotIn("KC评论", body)
        # Do not truncate an overlong opening or export an attribution as card copy.
        long = body.replace(lead, "下游企业" * 40 + "。")
        digest = wechat.digest_from_markdown(long)
        self.assertNotIn("译摘", digest)
        self.assertNotIn("下游", digest)

    def test_daily_reading_is_not_mislabelled_as_a_translation(self):
        root = self.root / "xhs_notes/dropbox/261207/shard_0/fixture"
        root.mkdir(parents=True)
        (root / "source_mineru.md").write_text(ORIGINAL)
        status = {"source_pdf": "worldbank.pdf"}
        lead = "样本港口的货物交付周期缩短了，生产商手里的订单却和此前差不多。船期调整也能让同一批货提前到港。"
        args = SimpleNamespace(wechat_prompt_chars=12000, wechat_length=1200,
                               model="model", deepseek_base_url="https://api.deepseek.com")
        with patch.object(daily, "safe_generate_text", return_value="# " + TITLE + "\n\n" + lead) as write, \
                patch.object(daily, "wechat_title_from_filename", return_value=(TITLE, {"selected_title": TITLE})), \
                patch.object(kc_commentary, "enrich_kc_commentary", side_effect=lambda body, **kw: body + COMMENT):
            daily.generate_wechat_article(root, "worldbank.pdf", ORIGINAL, args, status)
        self.assertIn("独立解读", write.call_args.kwargs["system_content"])
        self.assertIn("逐段拆解", write.call_args.args[0])
        self.assertNotIn("wechat_source_excerpt_edition", status)
        self.assertEqual(status["wechat_reading_edition"], "2026-12-08")
        body = (root / "wechat_article.md").read_text()
        self.assertIn("**KC解读**", body)
        self.assertNotIn("原文译摘", body)
        self.assertEqual(wechat.digest_from_markdown(body), lead)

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
                        patch.object(reports, "render_pdf", side_effect=lambda md, figs, path, title: path.write_bytes(b"%PDF-test translation")), \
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

    def test_historical_recovery_ignores_stray_article_but_new_editions_require_binding(self):
        for folder in ("260914", "261202"):
            path = self.root / "institutions" / folder / "report"
            path.mkdir(parents=True)
            (path / "translated.md").write_text("原有译稿")
            (path / "wechat_article.md").write_text("未经验证的侧稿")
            if folder == "260914":
                self.assertEqual(translated_wechat_markdown(path, {}), "原有译稿")
            else:
                with self.assertRaisesRegex(ValueError, "Unbound"):
                    translated_wechat_markdown(path, {})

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
