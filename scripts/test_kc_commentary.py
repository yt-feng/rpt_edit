from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import kc_commentary as kc
from probe_kc_commentary import BODY, ORIGINAL

ANCHOR = "欧盟统计局的调查显示，2025 年欧盟小型企业中"
ORIG = "AI use among 17% of small businesses in the EU"
EVIDENCE = dict(title="Putting AI to work", publisher="经合组织", date="2025-06-11",
                url="https://www.oecd.org/en/examplereport.html",
                passage="Skills and data readiness can influence the cost of integration.")
PLAN = dict(index=0, method="对照与反事实", question="规模能否替代对岗位技能的观察？", query="enterprise AI skills")
ANSWER = dict(adjacent_quote=ANCHOR, report_quote=ORIG, anchor="欧盟小型企业使用人工智能的比例是17%。",
              source_no=1, web_quote="Skills and data readiness can influence the cost of integration",
              comparison="经合组织指出，人员技能和数据准备可能影响整合成本。",
              interpretation="企业规模可能只是这些条件的替代指标，行业构成也会影响表面差距。",
              test="可以比较同一行业内培训条件相近的企业，看大小企业的差距是否收窄。")
SOURCE_ANSWER = {**ANSWER, "source_no": 0, "web_quote": "", "comparison": ""}


class EditorialTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.call = dict(source_text=ORIGINAL, source_title="Public topic", institution="Eurostat",
                         report_dir=self.root, api_key="test-only", base_url="https://api.deepseek.com",
                         model="deepseek-flash", edition_date=date(2026, 12, 2))

    def test_later_comparison_keeps_exact_source_and_is_followed_by_comment(self):
        earlier = "研究人员梳理了各地企业的规模及行业分布，调查覆盖多个地区和不同类型的企业。"
        body = ("# 企业调查\n\n" + (earlier + "\n\n") * 6 + BODY + "\n## 数据说明\n")
        source = "Intro.\n" + "X" * 16000 + "\n" + ORIGINAL + "\n" + "Z" * 18000
        with patch.object(kc, "ask_json", side_effect=[{**PLAN, "index": 6, "query": ""}, SOURCE_ANSWER]) as model:
            output = kc.enrich_kc_commentary(body, **{**self.call, "source_text": source})
        self.assertLess(output.index("17%"), output.index("KC评论"))
        self.assertLess(output.index("KC评论"), output.index("## 数据说明"))
        self.assertIn(ORIG, " ".join(model.call_args.args[1]["report_evidence"].values()))
        self.assertIn(json.loads((self.root / "kc_commentary.json").read_text())["report_quote"], source)

    def test_long_article_context_is_bounded_and_keeps_its_end(self):
        paragraphs = [f"第{i}段记录了同一组企业在不同阶段的生产与采购情况，包含完整的比较范围和原始数据。" for i in range(25)]
        result = kc.article_paragraphs("\n".join(paragraphs))
        self.assertEqual(len(result), 12)
        self.assertEqual(result[0], (0, paragraphs[0]))
        self.assertEqual(result[-1], (24, paragraphs[-1]))
        source = "X" * 30000 + "End of study."
        context = kc.report_context(source, "统计年份为2026年。")
        self.assertTrue(context.endswith("End of study."))
        self.assertLessEqual(len(context), 14003)

    def test_new_comment_is_separate_bound_and_reused(self):
        body = BODY + "\n> **KC评论：** 原来的评论。\n"
        (self.root / "kc_editor_notes.md").write_text("编辑认为两类企业的数据治理成本可能不同。")
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]) as fetch, \
                patch.object(kc, "ask_json", side_effect=[PLAN, ANSWER, {"accepted": True}]) as model:
            output = kc.enrich_kc_commentary(body, **self.call)
            self.assertEqual(kc.enrich_kc_commentary(body, **self.call), output)
        self.assertIn(BODY.rstrip(), output)
        self.assertEqual(output.count("KC评论"), 1)
        self.assertNotIn("原来的评论", output)
        self.assertIn(EVIDENCE["url"], output)
        self.assertEqual(fetch.call_args.args, ("enterprise AI skills",))
        self.assertEqual(model.call_count, 3)
        audit = json.loads((self.root / "kc_commentary.json").read_text())
        self.assertEqual(audit["status"], "web_supported")
        self.assertTrue(audit["human_note_supplied"])
        self.assertEqual(audit["edition_date"], self.call["edition_date"].isoformat())
        self.assertEqual(audit["reference"]["url"], EVIDENCE["url"])

    def test_numbered_exact_spans_do_not_depend_on_model_transcription(self):
        answer = {k: v for k, v in ANSWER.items() if not k.endswith("_quote")}
        answer.update(adjacent_id=1, report_id=1, web_id=1)
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]), patch.object(kc, "ask_json",
                 side_effect=[PLAN, answer, {"accepted": True}]) as model:
            output = kc.enrich_kc_commentary(BODY, **self.call)
        audit = json.loads((self.root / "kc_commentary.json").read_text())
        self.assertIn(EVIDENCE["url"], output)
        self.assertIn(audit["web_quote"], EVIDENCE["passage"])
        self.assertIn(audit["report_quote"], ORIGINAL)
        self.assertNotIn("editor_hypothesis", model.call_args_list[0].args[1])
        with self.assertRaises(ValueError):
            kc.grounded_comment({**answer, "web_id": 92}, ANCHOR, ORIGINAL, [EVIDENCE])

    def test_external_claim_without_exact_evidence_rewritten_source_only(self):
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]), patch.object(kc, "ask_json",
                side_effect=[PLAN, {**ANSWER, "web_quote": "There is a value invented."}, SOURCE_ANSWER]):
            output = kc.enrich_kc_commentary(BODY, **self.call)
        self.assertNotIn(EVIDENCE["publisher"], output)
        self.assertIn(SOURCE_ANSWER["test"], output)
        self.assertEqual(json.loads((self.root / "kc_commentary.json").read_text())["status"], "report_only")

    def test_external_number_mismatch_is_corrected_and_reviewed_before_use(self):
        invalid = {**ANSWER, "comparison": "经合组织称半数企业成本下降了70%。"}
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]), patch.object(kc, "ask_json",
                side_effect=[PLAN, invalid, ANSWER, {"accepted": True}]) as model:
            output = kc.enrich_kc_commentary(BODY, **self.call)
        self.assertIn(EVIDENCE["url"], output)
        self.assertNotIn("70%", output)
        self.assertEqual([c.kwargs["label"] for c in model.call_args_list][-2:],
                         ["kc_editorial_revision", "kc_evidence_review"])

    def test_corrects_an_unsupported_inference_and_rechecks_it(self):
        correction = {"accepted": False, "correction": "行业构成未经观察，需要用假设语气。"}
        repaired = {**ANSWER, "interpretation": "如果同行业企业的落差较小，行业构成可能解释一部分规模差异。"}
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]), patch.object(kc, "ask_json",
                side_effect=[PLAN, ANSWER, correction, repaired, {"accepted": True}]) as model:
            output = kc.enrich_kc_commentary(BODY, **self.call)
        self.assertIn(repaired["interpretation"], output)
        self.assertEqual([c.kwargs["label"] for c in model.call_args_list][-3:],
                         ["kc_evidence_review", "kc_editorial_revision", "kc_evidence_review"])

    def test_preserves_existing_body_if_model_unavailable_or_historical(self):
        with patch.object(kc, "ask_json", side_effect=RuntimeError) as model:
            for settings in ({"edition_date":date(2026, 12, 1)}, {"base_url":"https://example.invalid"}):
                self.assertEqual(kc.enrich_kc_commentary(BODY, **{**self.call, **settings}), BODY)
            model.assert_not_called()
            self.assertEqual(kc.enrich_kc_commentary(BODY, **self.call), BODY)

    def test_rejects_unsupported_figures_spans_and_uncited_web_facts(self):
        for change in ({"comparison":"经合组织估计成本能降85%。"}, {"report_quote":"This was never measured."},
                       {"adjacent_quote":"未经引用的段落"}, {"source_no":2},
                       {"source_no":0}, {"interpretation":"企业已实现73%的生产率增幅。"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                kc.grounded_comment({**ANSWER, **change}, ANCHOR + " 17%", ORIGINAL, [EVIDENCE])

    def test_explicit_public_terms_can_steer_search_without_exposing_the_note(self):
        (self.root / "kc_editor_notes.md").write_text("值得检验的观察另行讨论。\n公开检索词：AI adoption firm size")
        with patch.object(kc, "find_evidence", return_value=[EVIDENCE]) as fetch, patch.object(kc, "ask_json",
                 side_effect=[PLAN, ANSWER, {"accepted": True}]):
            kc.enrich_kc_commentary(BODY, **self.call)
        self.assertEqual(fetch.call_args.args, ("AI adoption firm size",))
        self.assertTrue(json.loads((self.root / "kc_commentary.json").read_text())["query_from_editor"])

    def test_only_public_topical_terms_reach_search(self):
        for query in ("https://internal.invalid/x", "client name Apple", "company contract 9876543", "Public topic",
                      "employee@domain.example", "秘密报告原名", ""):
            self.assertEqual(kc.public_query(query, "Public topic"), "")
        self.assertEqual(kc.public_query("AI adoption enterprise skills", "Public topic"), "AI adoption enterprise skills")


if __name__ == "__main__":
    unittest.main()
